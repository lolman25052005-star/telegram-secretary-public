import os
from dotenv import load_dotenv
from runtime_config import read_secret, validate_environment

# Server containers use explicitly mounted credentials only.
if os.getenv('SECRETARY_ENV', 'development') == 'development':
    load_dotenv()

TELEGRAM_BOT_TOKEN = read_secret('TELEGRAM_BOT_TOKEN')
OPENAI_API_KEY = read_secret('OPENAI_API_KEY')
validate_environment(TELEGRAM_BOT_TOKEN)
