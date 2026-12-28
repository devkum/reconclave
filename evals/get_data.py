"""
evals/get_data.py: puts the exam's datasets in evals/data/, one folder of CSVs each.

Three are real public datasets, downloaded once from a fixed place. Each file has a
fingerprint (a SHA-256 hash) written below: if even one character of a download is
different, the fingerprint changes and the file is refused. So everybody marks the
same data. The SaaS demo is made by our own generator.

    python -m evals.get_data

Where they come from (and their licences):
  flights   nycflights13 on PyPI, all flights from New York in 2013 (CC0)
  bikes     UCI Bike Sharing, Washington DC 2011-2012 (CC BY 4.0, Fanaee-T 2013)
  hospital  UCI Diabetes 130-US hospitals, 1999-2008 (CC BY 4.0, Clore et al. 2014)
  olist     Olist Brazilian e-commerce, 2016-2018 (CC BY-NC-SA 4.0)
"""

import hashlib
import io
import tarfile
import urllib.request
import zipfile
from pathlib import Path

DATA_DIR = Path(__file__).parent / "data"

FLIGHTS = ("https://files.pythonhosted.org/packages/a1/6a/ce6fe2de399a54e1fc4c4b60c61987854974b936bab6d0f6444bc76939db/"
           "nycflights13-0.0.3.tar.gz")
FLIGHTS_HASH = "d9ef2f5cf1bebca7e30b4daf69dcd7a8fd71f25b7196f5dc489879ad7e3e8a37"
GITHUB = "https://raw.githubusercontent.com/"
OLIST = GITHUB + "spdrio/Brazilian-E-Commerce-Public-Dataset-by-Olist/fa0cc6d1aff713d3c8b9a1e633b56889881848bf/files/"

# dataset -> {file name here: (address, fingerprint)}. The long codes in the addresses pin one exact version.
FILES = {
    "bikes": {"bike_days.csv": (
        GITHUB + "christophM/interpretable-ml-book/8f470c85e5ed4ebd69de74425cb9832f1bdc25eb/data/bike-sharing-daily.csv",
        "a6bcf826782d3c0fbfdcbeead17cd0884185a0dafe8ff10cd48a874ee7ba18be")},
    "hospital": {"hospital_stays.csv": (
        GITHUB + "nishitraj0809/Diabetes-Readmission-Prediction/6991ec7dbd33690f34614a299cbfbdd86bdf8856/diabetic_data.csv",
        "da21942c25a10a51a8842907ab01a8530b06232616b17d317441d592a20c4359")},
    "olist": {
        "category_translation.csv": (OLIST + "product_category_name_translation.csv",
                                     "9da093e114e517534d7a6903b253b0d24a582830b99ea9e8ef48a90b79d60967"),
        "customers.csv": (OLIST + "olist_customers_dataset.csv",
                          "983a422239e1712ded753b3bf9ecf47dc73f144d306029dcfa99e70a226883d2"),
        "order_items.csv": (OLIST + "olist_order_items_dataset.csv",
                            "0bc4d068c4fe38cbb01bd90e8746e3c613fe7b4baef75fab7b0e329701c3e279"),
        "order_payments.csv": (OLIST + "olist_order_payments_dataset.csv",
                               "4f713964f2815dbbaa40b9488268c55aac3627bfce5aa96cf58d1f3616de3cc0"),
        "order_reviews.csv": (OLIST + "olist_order_reviews_dataset.csv",
                              "0dff69f6fed33a13648020198ea94d7ae12afbdd4904186c6cd904e27a3e1ccd"),
        "orders.csv": (OLIST + "olist_orders_dataset.csv",
                       "8df58ef3d2d7e9944010f7beecd9b75367f5588ec6e3c91cec19ae3345ef9ecf"),
        "products.csv": (OLIST + "olist_products_dataset.csv",
                         "3e6569628a17fbc75fd206ee357b59e20364b9afa90f5b6cd5b4d624c58aa9cc"),
        "sellers.csv": (OLIST + "olist_sellers_dataset.csv",
                        "1f643d2b950373b85735e7794b20986f528d7a000432e7c6f9bcbb44d0846a0e"),
    },
}


def download(url: str, expected_hash: str) -> bytes:
    """Fetch one file and refuse it unless its fingerprint matches."""
    with urllib.request.urlopen(url, timeout=120) as reply:
        content = reply.read()
    if hashlib.sha256(content).hexdigest() != expected_hash:
        raise ValueError(f"The file at {url} is not the one the answer key was made from, so it was not used.")
    return content


def _get_flights(folder: Path) -> None:
    """The flights come as a package: take only its CSV files out, by name."""
    with tarfile.open(fileobj=io.BytesIO(download(FLIGHTS, FLIGHTS_HASH))) as package:
        for member in package.getmembers():
            name = Path(member.name).name
            if not member.isfile() or "/data/" not in member.name:
                continue
            content = package.extractfile(member).read()
            if name == "flights.csv.zip":
                name, content = "flights.csv", zipfile.ZipFile(io.BytesIO(content)).read("flights.csv")
            (folder / name).write_bytes(content)


def get(dataset: str) -> Path:
    """The folder of one dataset, made or downloaded the first time."""
    folder = DATA_DIR / dataset
    done = folder / ".complete"   # written last, so a download that broke off is started again
    if done.exists():
        return folder
    print(f"Getting the {dataset} data (only the first time)...")
    folder.mkdir(parents=True, exist_ok=True)
    if dataset == "saas":
        from data.generate_saas import generate
        generate(folder)
    elif dataset == "flights":
        _get_flights(folder)
    else:
        for name, (url, expected_hash) in FILES[dataset].items():
            (folder / name).write_bytes(download(url, expected_hash))
    done.touch()
    return folder


if __name__ == "__main__":
    for name in ("flights", "bikes", "hospital", "olist", "saas"):
        print(f"  {name}: {get(name)}")
