import pathlib

from magnet.twig2 import get_logger

log = get_logger("magnet")


class PATHS:
    PACKAGE_ROOT = pathlib.Path(__file__).parent
    DATASETS = PACKAGE_ROOT / "datasets"
    MODELS = PACKAGE_ROOT / "models"


if __name__ == '__main__':
    assert PATHS.PACKAGE_ROOT.is_dir()
    assert PATHS.DATASETS.is_dir()
    assert PATHS.MODELS.is_dir()

    print(f"Package root path: {PATHS.PACKAGE_ROOT}")
    print(f"Datasets path: {PATHS.DATASETS}")
    print(f"Models path: {PATHS.MODELS}")
