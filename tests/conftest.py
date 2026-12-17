import os

# No test may accidentally access the developer's Supabase project.
os.environ["SUPABASE_URL"] = "https://example.supabase.co"
os.environ["SUPABASE_SECRET_KEY"] = "test-secret"
