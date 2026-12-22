import os

# Antes de importar la app: load_dotenv no pisa lo que ya existe, así que las
# pruebas nunca usan las credenciales reales del .env.
os.environ.update(
    SUPABASE_URL="https://example.test",
    SUPABASE_SECRET_KEY="sb_secret_test",
    OPENAI_API_KEY="test",
    LIVEKIT_URL="wss://livekit.example.test",
    LIVEKIT_API_KEY="test-key",
    LIVEKIT_API_SECRET="test-secret-with-at-least-32-characters",
)
