from bot_context import DISCORD_TOKEN, client
from message_handlers import on_message, on_ready


if __name__ == "__main__":
    client.run(DISCORD_TOKEN)
