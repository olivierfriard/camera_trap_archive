"""Add optional camera-trap notes without changing existing records."""
from pathlib import Path

from dotenv import dotenv_values
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

SCHEMA = 'ALTER TABLE public.fototrappole ADD COLUMN IF NOT EXISTS notes TEXT;'


def main():
    config = dotenv_values(Path(__file__).resolve().parent.parent / '.env')
    engine = create_engine(make_url(config['db_url']).set(password=None), connect_args={
        'connect_timeout': 10,
        'options': '-c lock_timeout=10000 -c statement_timeout=30000',
    })
    try:
        with engine.begin() as conn:
            conn.execute(text(SCHEMA))
    finally:
        engine.dispose()
    print('Camera-trap notes column created.')


if __name__ == '__main__':
    main()
