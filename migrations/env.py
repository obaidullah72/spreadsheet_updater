from alembic import context

from app.core.config import Settings
from app.db.connection import Database
from app.db.models import Base

settings = Settings()
database = Database(settings.database_url.get_secret_value() if settings.database_url else None)
if database.engine is None:
    raise RuntimeError(database.error)

if context.is_offline_mode():
    context.configure(dialect_name="postgresql", target_metadata=Base.metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()
else:
    with database.engine.connect() as connection:
        context.configure(connection=connection, target_metadata=Base.metadata)
        with context.begin_transaction():
            context.run_migrations()
