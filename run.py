import os

from app import create_app

app = create_app("production" if os.getenv("AGENT_ENV", os.getenv("FLASK_ENV")) == "production" else "default")

if __name__ == '__main__':
    app.run(debug=app.debug)
