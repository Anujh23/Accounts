"""Flask app — read-only Cashfree / Easebuzz / settlement viewer (see accounts/)."""
from dotenv import load_dotenv
from flask import Flask, redirect

from accounts import bp as accounts_bp

load_dotenv()
app = Flask(__name__)
app.register_blueprint(accounts_bp)


@app.route("/")
def index():
    return redirect("/accounts/")


if __name__ == "__main__":
    app.run(debug=False, port=5000, threaded=True)
