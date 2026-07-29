import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
import os
import sys

# Manual .env loading
env_path = '/Users/arnaldomartinez/Documents/Documentos - Mac mini de Arnaldo/ArreguiHub/backend/.env'
if os.path.exists(env_path):
    with open(env_path) as f:
        for line in f:
            if '=' in line and not line.strip().startswith('#'):
                try:
                    key, value = line.strip().split('=', 1)
                    os.environ[key] = value.replace('"', '').replace("'", "").strip()
                except:
                    pass

def test_smtp():
    user = os.getenv("SMTP_USER")
    password = os.getenv("SMTP_PASSWORD")
    server_host = os.getenv("SMTP_SERVER", "smtp.gmail.com")
    port_str = os.getenv("SMTP_PORT", "587")
    port = int(port_str)
    from_email = os.getenv("SMTP_FROM_EMAIL", user)

    print(f"Probando conexion SMTP para: {user}")
    print(f"Servidor: {server_host}:{port}")

    if not user or not password:
        print("Error: No se encontraron credenciales en el .env")
        return

    try:
        msg = MIMEMultipart()
        msg['From'] = from_email
        msg['To'] = user
        msg['Subject'] = "PRUEBA TECNICA: Arregui Hub Mailer"
        
        body = "Si recibes esto, la configuracion de SMTP es CORRECTA."
        msg.attach(MIMEText(body, 'plain'))

        print("Conectando al servidor...")
        # Forzar conexion TLS
        server = smtplib.SMTP(server_host, port)
        server.set_debuglevel(1)
        print("Iniciando TLS (EHLO)...")
        server.ehlo()
        server.starttls()
        server.ehlo()
        print("Iniciando login...")
        server.login(user, password)
        print("Enviando mensaje...")
        server.send_message(msg)
        server.quit()
            
        print("\n¡EXITO! El correo de prueba fue enviado.")
    except Exception as e:
        print(f"\nERROR al enviar correo: {e}")

if __name__ == "__main__":
    test_smtp()
