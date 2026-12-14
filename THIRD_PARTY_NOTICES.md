# Third-party notices

This project is MIT-licensed (see `LICENSE`). It depends on the following
third-party components, each under its own license. None of their source
code is vendored into this repository; they are fetched at build/deploy
time (pip / npm / Docker Hub) under their respective licenses.

## go2rtc (Docker image `alexxit/go2rtc`, pulled by docker-compose)

MIT License — Copyright (c) 2022 Alexey Khit

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
SOFTWARE.

Source: https://github.com/AlexxIT/go2rtc — used unmodified as a separate
service container (stream relay); we do not redistribute its binary in this
repository.

## Runtime Python dependencies (pip)

- FastAPI, Starlette, Pydantic — MIT License
- Uvicorn — BSD-3-Clause
- psycopg (PostgreSQL adapter) — LGPL-3.0 (linked dynamically)
- cryptography — Apache-2.0 / BSD dual licensed
- argon2-cffi — MIT License (Argon2 password hashing)

## Build-time only

- TypeScript compiler — Apache-2.0 (used to compile `app/frontend/main.ts`;
  no TypeScript runtime code is shipped beyond the compiled output)
- FFmpeg (system package in the image) — LGPL-2.1+ (invoked as a separate
  process; no library linking)
