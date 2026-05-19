# Local Whiteboard

Local LAN whiteboard built with `FastAPI` and `uvicorn`.

## Features

- Shared board by key
- Local-only admin panel for generating board links
- Live text sync over WebSocket
- Per-user multi-tab text workspace
- Create, rename, and delete text tabs
- Paste images directly into the board
- Upload and delete shared files
- JSON export and text download
- Windows `PyInstaller` build script

## Requirements

- Python 3.10+
- Packages:

```bash
pip install fastapi uvicorn python-multipart
```

## Run locally

```bash
python local_whiteboard_app.py
```

Then open:

```text
http://127.0.0.1:8765/admin
```

## Build EXE

Use the included batch file:

```bat
build.bat
```

Output:

```text
dist\LocalWhiteboard.exe
```

## Notes

- Text tabs are separated by user name inside the same board key.
- Images and files are still shared across everyone on the same board key.
- Board data is stored in `whiteboard_instances/`.
- The admin panel is intended for local access only.
