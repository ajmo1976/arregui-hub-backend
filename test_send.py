import os
import sys

# Add the project root to sys.path so 'app' can be found
sys.path.append(os.path.dirname(os.path.abspath(__file__)))

from app.api.v1.whatsapp import send_whatsapp_reply

def main():
    print(send_whatsapp_reply("01466138013", "Mensaje de prueba desde el servidor de ArreguiHub."))

if __name__ == "__main__":
    main()
