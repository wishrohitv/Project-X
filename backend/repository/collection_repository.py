from database import SessionLocal
from models import CollectionData, Collections, Posts
from modules import datetime, delete, func, or_, select, sessionmaker, update
from utils import (
    AppError,
    BadRequestError,
    ConflictError,
    ForbiddenError,
    InternalServerError,
    ResourceNotFoundError,
    SuccessResponse,
    datetime_utc,
)

from .feed_repository import _query_posts


def _collections():
    pass


def _collection_to_dict(collection: Collections, post_count: int) -> dict:
    return {
        "id": collection.id,
        "name": collection.name,
        "description": collection.description,
        "owner": collection.owner,
        "created_at": collection.created_at.isoformat()
        if collection.created_at
        else None,
        "updated_at": collection.updated_at.isoformat()
        if collection.updated_at
        else None,
        "post_count": post_count or 0,
    }


def _count_collection_posts(session, collection_id: int) -> int:
    # Saved posts that are not soft-deleted
    stmt = (
        select(func.count(CollectionData.id))
        .select_from(CollectionData)
        .join(Posts, Posts.id == CollectionData.post_id)
        .where(
            CollectionData.collection_id == collection_id,
            Posts.is_deleted.is_(False),
        )
    )
    return session.scalar(stmt) or 0


def _list_collections(user_id: int, session_user_id: int):
    if user_id != session_user_id:
        raise ForbiddenError("You can only view your own collections")

    session = SessionLocal()
    try:
        # Saved posts that are not soft-deleted, per collection
        post_count = (
            select(func.count(CollectionData.id))
            .select_from(CollectionData)
            .join(Posts, Posts.id == CollectionData.post_id)
            .where(
                CollectionData.collection_id == Collections.id,
                Posts.is_deleted.is_(False),
            )
            .correlate(Collections)
            .scalar_subquery()
        )
        stmt = (
            select(Collections, post_count.label("post_count"))
            .where(Collections.owner == user_id)
            .order_by(Collections.updated_at.desc(), Collections.id.desc())
        )
        rows = session.execute(stmt).all()

        return SuccessResponse(
            data=[_collection_to_dict(row[0], row.post_count) for row in rows],
            message="Fetched collections",
        )
    except AppError:
        raise
    except Exception as e:
        raise InternalServerError("Error while fetching collections") from e
    finally:
        session.close()


def _get_collection_posts(
    collection_id: int,
    session_user_id: int,
    limit: int = 10,
    offset: int = 0,
):
    session = SessionLocal()
    try:
        collection = (
            session.query(Collections)
            .where(
                Collections.id == collection_id, Collections.owner == session_user_id
            )
            .first()
        )
        if not collection:
            raise ResourceNotFoundError("Collection not found")

        # Saved posts that are not deleted; others' private posts stay hidden
        join_model = CollectionData
        join_conditions = CollectionData.post_id == Posts.id
        conditions = [
            CollectionData.collection_id == collection_id,
            Posts.is_deleted.is_(False),
            or_(Posts.visibility.is_(True), Posts.user_id == session_user_id),
        ]
        posts = _query_posts(
            conditions=conditions,
            offset=offset,
            limit=limit,
            session_user_id=session_user_id,
            join_model=join_model,
            join_conditions=join_conditions,
        )

        return SuccessResponse(
            data={
                "collection": _collection_to_dict(
                    collection, _count_collection_posts(session, collection_id)
                ),
                "posts": posts,
            },
            message="Fetched collection",
        )
    except AppError:
        raise
    except Exception as e:
        raise InternalServerError("Error while fetching collection") from e
    finally:
        session.close()


def _create_collection(
    name: str,
    session_user_id: int,
    description: str | None = None,
):
    session = SessionLocal()
    try:
        stmt = Collections(name=name, description=description, owner=session_user_id)
        session.add(stmt)
        session.commit()
        session.refresh(stmt)

        return SuccessResponse(
            data=_collection_to_dict(stmt, 0),
            status_code=201,
            message="Collection created successfully",
        )
    except AppError:
        raise
    except Exception as e:
        session.rollback()
        raise InternalServerError("Error while creating collections") from e
    finally:
        session.close()


def _update_collection(
    collection_id: int,
    session_user_id: int,
    name: str | None,
    description: str | None = None,
):
    session = SessionLocal()
    try:
        collection = (
            session.query(Collections)
            .where(
                Collections.id == collection_id, Collections.owner == session_user_id
            )
            .first()
        )
        if not collection:
            raise ResourceNotFoundError("Collection not found")
        if not isinstance(name, str) or not name.strip():
            raise BadRequestError("Collection name is required")
        if description is not None and not isinstance(description, str):
            raise BadRequestError("Collection description must be a string")

        collection.name = name.strip()
        # None keeps the current description, an empty string clears it
        if description is not None:
            collection.description = description
        session.commit()
        session.refresh(collection)

        return SuccessResponse(
            data=_collection_to_dict(
                collection, _count_collection_posts(session, collection_id)
            ),
            message="Collection updated successfully",
        )
    except AppError:
        session.rollback()
        raise
    except Exception as e:
        session.rollback()
        raise InternalServerError("Error while updating collection") from e
    finally:
        session.close()


def _add_post_to_collection(collection_id: int, session_user_id: int, post_id: int):
    session = SessionLocal()
    try:
        collection = (
            session.query(Collections)
            .where(
                Collections.id == collection_id, Collections.owner == session_user_id
            )
            .first()
        )
        if not collection:
            raise ResourceNotFoundError("Collection not found")
        post = (
            session.query(Posts)
            .where(Posts.id == post_id, Posts.is_deleted.is_(False))
            .first()
        )
        if not post:
            raise ResourceNotFoundError("Post not found")
        already_saved = (
            session.query(CollectionData)
            .where(
                CollectionData.collection_id == collection_id,
                CollectionData.post_id == post_id,
            )
            .first()
        )
        if already_saved:
            raise ConflictError("Post is already in this collection")

        stmt = CollectionData(collection_id=collection_id, post_id=post_id)
        session.add(stmt)
        # Touch the collection so it moves to the top of the list
        collection.updated_at = datetime_utc()
        session.commit()
    except AppError:
        session.rollback()
        raise
    except Exception as e:
        session.rollback()
        raise InternalServerError("Error while adding post to collection") from e
    finally:
        session.close()


def _remove_post_to_collection(collection_id: int, session_user_id: int, post_id: int):
    session = SessionLocal()
    try:
        collection = (
            session.query(Collections)
            .where(
                Collections.id == collection_id, Collections.owner == session_user_id
            )
            .first()
        )
        if not collection:
            raise ResourceNotFoundError("Collection not found or unauthorized")
        stmt = delete(CollectionData).filter_by(
            collection_id=collection_id, post_id=post_id
        )
        session.execute(stmt)
        session.commit()
    except AppError:
        session.rollback()
        raise
    except Exception as e:
        session.rollback()
        raise InternalServerError("Error while removing post from collection") from e
    finally:
        session.close()


def _delete_collection(collection_id: int, session_user_id: int):
    session = SessionLocal()
    try:
        collection = (
            session.query(Collections)
            .where(
                Collections.id == collection_id, Collections.owner == session_user_id
            )
            .first()
        )
        if not collection:
            raise ResourceNotFoundError("Collection not found or unauthorized")
        stmt = delete(CollectionData).filter_by(collection_id=collection_id)
        stmt1 = delete(Collections).filter_by(id=collection_id)
        session.execute(stmt)
        session.execute(stmt1)
        session.commit()
    except AppError:
        session.rollback()
        raise
    except Exception as e:
        session.rollback()
        raise InternalServerError(f"Error while deleting collection") from e
    finally:
        session.close()
