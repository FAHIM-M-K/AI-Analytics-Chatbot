"""Groq model selection shared by SQL drafts and investigation planning."""
import os


def groq_model():
    return os.getenv("INVESTIGATION_MODEL", "openai/gpt-oss-120b")
