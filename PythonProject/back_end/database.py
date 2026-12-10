import os

from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import URL
from sqlalchemy.engine import make_url

db = SQLAlchemy()


def init_database(app):
    """Configure PostgreSQL from Render's DATABASE_URL or legacy local settings."""
    database_url = os.getenv("DATABASE_URL")

    if database_url:
        if database_url.startswith("postgres://"):
            database_url = "postgresql://" + database_url[len("postgres://"):]
        database_url = make_url(database_url)
        if database_url.drivername in ("postgres", "postgresql"):
            database_url = database_url.set(
                drivername="postgresql+psycopg2"
            )
    else:
        password = os.getenv("HOMER_DB_PASSWORD")
        if not password:
            raise RuntimeError(
                "Не задан DATABASE_URL или HOMER_DB_PASSWORD."
            )

        database_url = URL.create(
            drivername="postgresql+psycopg2",
            username=os.getenv("HOMER_DB_USER", "postgres"),
            password=password,
            host=os.getenv("HOMER_DB_HOST", "localhost"),
            port=int(os.getenv("HOMER_DB_PORT", "5432")),
            database=os.getenv("HOMER_DB_NAME", "homer_db"),
        )

    app.config["SQLALCHEMY_DATABASE_URI"] = database_url
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {"pool_pre_ping": True}

    db.init_app(app)
