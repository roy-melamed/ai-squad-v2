# The browser that tries finished work and takes the pictures of it. It runs without a network.
# The version is pinned: raise it on purpose, then run the tests.
FROM python:3.12.10-slim-bookworm
ENV PLAYWRIGHT_BROWSERS_PATH=/browsers
RUN pip install --no-cache-dir playwright==1.52.0 && playwright install --with-deps --only-shell chromium \
    && rm -rf /var/lib/apt/lists/*
