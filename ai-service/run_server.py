import uvicorn
import sys
import os

# Add current directory to path
sys.path.append(os.path.dirname(os.path.abspath(__file__)))

from main import app

if __name__ == "__main__":
    print("Starting server on port 8001...")
    uvicorn.run(app, host="127.0.0.1", port=8001)
