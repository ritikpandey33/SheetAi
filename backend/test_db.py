"""Check if chat tables exist in the database."""
from sqlalchemy import create_engine, text, inspect

engine = create_engine(
    "postgresql://postgres:73072Priyanshu@db.quodtwmxmyywehaxiuux.supabase.co:5432/postgres"
)

with engine.connect() as conn:
    inspector = inspect(engine)
    tables = inspector.get_table_names()
    print(f"All tables: {tables}")
    
    if 'chat_sessions' in tables:
        print("✓ chat_sessions exists")
    else:
        print("✗ chat_sessions NOT FOUND — need to create it")
    
    if 'chat_messages' in tables:
        print("✓ chat_messages exists")
    else:
        print("✗ chat_messages NOT FOUND — need to create it")
