from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from .config import Settings


class Database:
    def __init__(self, config: Settings):
        self.engine = create_async_engine(config.database_url, pool_pre_ping=True)
        if config.database_url.startswith("sqlite"):

            @event.listens_for(self.engine.sync_engine, "connect")
            def sqlite_fk(connection, _):
                connection.execute("PRAGMA foreign_keys=ON")

        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)


async def get_db(request):
    async with request.app.state.db.sessions() as db:
        yield db
