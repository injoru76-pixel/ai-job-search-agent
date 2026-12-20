# check_models.py — показывает доступные модели для всех провайдеров, у которых есть ключ в .env
from ai_client import PROVIDER_NAMES, AIClient, get_env_key
from config_manager import load_env, setup_console_utf8

if __name__ == "__main__":
    setup_console_utf8()
    load_env()
    for name in PROVIDER_NAMES:
        key, env_name = get_env_key(name)
        if not key:
            print(f"— {name}: ключа нет в .env")
            continue
        try:
            models = AIClient(name).list_models()
            print(f"✅ {name} ({env_name}): {len(models)} моделей")
            for m in models:
                print("   ", m)
        except Exception as e:
            print(f"❌ {name}: {e}")
