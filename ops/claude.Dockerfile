# The image Claude runs in. The version is pinned: raise it on purpose, then run the tests.
FROM node:22-slim
RUN npm install -g @anthropic-ai/claude-code@2.1.358
