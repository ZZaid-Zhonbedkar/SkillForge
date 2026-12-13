"""Compatibility entry point. The application implementation lives in main.py."""
from main import app

if __name__ == "__main__":
    app.run(debug=False)
