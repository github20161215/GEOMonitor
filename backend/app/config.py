import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent.parent
DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "mysql+pymysql://root:your_password@127.0.0.1:3306/answerbit_geo?charset=utf8mb4",
)
APP_NAME = os.getenv("APP_NAME", "AnswerBit GEO Admin")
APP_HOST = os.getenv("APP_HOST", "0.0.0.0")
APP_PORT = int(os.getenv("APP_PORT", "8088"))
APP_ROOT_PATH = os.getenv("APP_ROOT_PATH", "").rstrip("/")
