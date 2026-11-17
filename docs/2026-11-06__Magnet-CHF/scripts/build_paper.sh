#!/bin/sh
set -eu

# Run inside a contained environment with Inkscape, XeLaTeX and Biber available.
script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
paper_dir=$(CDPATH= cd -- "$script_dir/.." && pwd)
cd "$paper_dir"

for figure in architecture-training architecture-inference; do
    inkscape "figures/$figure.svg" --export-area-page --export-filename="figures/$figure.pdf"
done

mkdir -p out
latexmk -pdfxe -interaction=nonstopmode -halt-on-error -file-line-error -outdir=out main.tex
