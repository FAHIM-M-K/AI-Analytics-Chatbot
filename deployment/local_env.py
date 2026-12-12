"""Create local release credentials without printing them or overwriting secrets."""
from secrets import token_hex

from dotenv import dotenv_values

from deployment.stack import RELEASE_ENV


def main():
    path = RELEASE_ENV
    path.parent.mkdir(exist_ok=True)
    if path.exists():
        print("Using existing local release configuration")
        return
    secrets = {
        name: token_hex(24)
        for name in ("RELEASE_DB_PASSWORD", "RELEASE_SERVICE_PASSWORD", "RELEASE_DEMO_PASSWORD")
    }
    key = dotenv_values(".env").get("GROQ_API_KEY")
    if key:
        secrets["GROQ_API_KEY"] = key
    with path.open("x", encoding="utf-8") as file:
        for name, value in secrets.items():
            file.write(f"{name}={value}\n")
    print("Created local release configuration")


if __name__ == "__main__":
    main()
