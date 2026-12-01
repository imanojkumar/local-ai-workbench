from multiprocessing import freeze_support
from launcher.portable_entry import main

if __name__ == "__main__":
    freeze_support()
    raise SystemExit(main("backend"))
