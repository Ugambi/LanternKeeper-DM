import requests
import json

def main():
    response = requests.post(
        url="https://openrouter.ai/api/v1/responses",
        headers={
            "Authorization": "Bearer YOUR_API_KEY",
        },
        json={
            "model": "gpt-4",
            "input": "Hello, world!"
        }
    )

if __name__ == "__main__":
    main()