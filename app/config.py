import os
from pathlib import Path

from dotenv import load_dotenv


ROOT_DIR = Path(__file__).resolve().parent.parent
load_dotenv(ROOT_DIR / ".env")

# gpt-4o-transcribe-diarize es el único modelo con diarización (diarized_json); está obsoleto y se apaga el 2027-02-26.
TRANSCRIPTION_MODEL = os.getenv(
    "OPENAI_TRANSCRIPTION_MODEL", "gpt-4o-transcribe-diarize"
)
SUMMARY_MODEL = os.getenv("OPENAI_SUMMARY_MODEL", "gpt-6-luna")
QA_MODEL = os.getenv("OPENAI_QA_MODEL", SUMMARY_MODEL)
