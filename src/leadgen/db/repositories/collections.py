from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from leadgen.db.models import VectorCollection


class VectorCollectionRepository:
    """
    Embedding provenance of Qdrant collections.

    Never commits, rolls back, or closes the session;
    the caller owns the transaction.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, name: str) -> VectorCollection | None:
        return await self._session.get(VectorCollection, name, populate_existing=True)

    async def list_all(self) -> list[VectorCollection]:
        stmt = select(VectorCollection).order_by(VectorCollection.name)
        return list((await self._session.scalars(stmt)).all())

    async def insert_if_absent(
        self, *, name: str, embedding_model: str, dimension: int, distance: str
    ) -> None:
        stmt = (
            pg_insert(VectorCollection)
            .values(
                name=name,
                embedding_model=embedding_model,
                dimension=dimension,
                distance=distance,
            )
            .on_conflict_do_nothing(index_elements=["name"])
        )
        await self._session.execute(stmt)

    async def delete(self, name: str) -> bool:
        stmt = (
            delete(VectorCollection)
            .where(VectorCollection.name == name)
            .returning(VectorCollection.name)
            .execution_options(synchronize_session=False)
        )
        return await self._session.scalar(stmt) is not None


__all__ = ["VectorCollectionRepository"]
