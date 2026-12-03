"""Store the sighting observer name separately from its account owner."""
from pathlib import Path

from dotenv import dotenv_values
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

SCHEMA = 'ALTER TABLE public.sighting ADD COLUMN IF NOT EXISTS observer_name TEXT;'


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
    print('Sighting observer name column created.')


if __name__ == '__main__':
    main()
