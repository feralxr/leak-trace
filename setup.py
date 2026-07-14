from setuptools import setup, find_packages

setup(
    name="leaktrace",
    version="0.1.0",
    description="Forensic traitor-tracing watermarking for docx, pdf, and images",
    packages=find_packages(),
    python_requires=">=3.10",
    install_requires=[
        "python-docx>=1.0",
        "pymupdf>=1.24",
        "pillow>=10.0",
        "numpy>=1.24",
        "scipy>=1.11",
        "reedsolo>=1.7",
        "pywavelets>=1.5",
    ],
    entry_points={
        "console_scripts": [
            "leaktrace=leaktrace.cli:main",
        ],
    },
)
