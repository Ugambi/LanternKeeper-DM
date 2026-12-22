from src.discord_frontend.bot_context import DISCORD_TOKEN, client
from src.discord_frontend.message_handlers import on_message, on_ready


if __name__ == "__main__":
    try:
        client.run(DISCORD_TOKEN, log_handler=None)
    finally:
        from src.discord_frontend.bot_context import log_listener
        log_listener.stop()
