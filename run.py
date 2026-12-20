# run.py — однократный запуск поиска без интерфейса (то же, что run_scheduled.py)
import sys

from run_scheduled import main

if __name__ == "__main__":
    sys.exit(main())
