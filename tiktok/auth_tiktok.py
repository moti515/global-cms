import os
import sys
import json
from google.oauth2 import service_account
from googleapiclient.discovery import build

def get_gdrive_service():
    try:
        key_dict = json.loads(os.environ['GDRIVE_SERVICE_ACCOUNT_KEY'])
        creds = service_account.Credentials.from_service_account_info(key_dict, scopes=['https://www.googleapis.com/auth/drive'])
        return build('drive', 'v3', credentials=creds)
    except KeyError:
        sys.exit("❌ ПОМИЛКА: Секрет GDRIVE_SERVICE_ACCOUNT_KEY не знайдено в змінних оточення!")
    except json.JSONDecodeError:
        sys.exit("❌ ПОМИЛКА: Вміст GDRIVE_SERVICE_ACCOUNT_KEY не є коректним JSON!")
    except Exception as e:
        sys.exit(f"❌ ПОМИЛКА ініціалізації Google Drive: {e}")
