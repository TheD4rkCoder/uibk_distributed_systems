#!/bin/sh
# report.md -> report.pdf (needs pandoc + xelatex). Keep it at max 3 pages.
cd "$(dirname "$0")"
pandoc report.md -o report.pdf --pdf-engine=xelatex \
	-V geometry:margin=2cm -V fontsize=10pt -V mainfont=Arial -V monofont=Menlo -V colorlinks
pdfinfo report.pdf | grep Pages
