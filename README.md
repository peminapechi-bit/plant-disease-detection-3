# Plant Disease Detection Lab

## Setup

1. Create a virtual environment: `py -m venv .venv`
2. Activate it in PowerShell: `.\.venv\Scripts\Activate.ps1`
3. Install packages: `pip install -r requirements.txt`
4. Copy `.env.example` to `.env` and set a strong `SECRET_KEY` and `GEMINI_API_KEY`.
5. Start the server: `py app.py`
6. Open `http://127.0.0.1:5000`.

The primary account is `Pemina` / `Plant@2506`. Admin credentials default to `admin` / `Admin@2506`; change them in `.env` before deployment. SQLite data is stored in `plant_lab.sqlite3`, and uploaded images are stored in `uploads/`.

## Feature checks

- Login/logout: use the Pemina account and confirm protected API calls stop after logout.
- Detection: upload/capture an image; Gemini requires `GEMINI_API_KEY`.
- Chat: send a question; microphone and speech output depend on browser support.
- Climate: search a Tamil Nadu district, town, village, or Indian location.
- Library, history, contact, feedback: create records and reload the app to confirm persistence.
- Admin: log in with the configured admin credentials and review database statistics.
