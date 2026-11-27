# The Newznab + SABnzbd shim for im28-bookorbit: lets BookOrbit's Book Requests search and download
# through Shelfmark and the shim's own public-domain sources (Standard Ebooks, Project Gutenberg, and
# LibriVox audiobooks from the Internet Archive).
# Standard library only. Source and tests: shim.py, test_shim.py next to this file.
FROM python:3.13-alpine@sha256:9ef1a599f863231c3d91e941389bfdc4a2d6070557243d54df1a4e57015b960e

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY shim.py /app/shim.py
USER 1000:1000
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=4)"]
CMD ["python", "/app/shim.py"]
