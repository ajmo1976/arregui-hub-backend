import google.generativeai as genai
from app.core.config import settings

if __name__ == "__main__":
    genai.configure(api_key=settings.GEMINI_API_KEY)
    model = genai.GenerativeModel('models/gemini-flash-latest')
    try:
        response = model.generate_content("Dime hola en una palabra")
        print(response.text)
    except Exception as e:
        print(f"Error: {e}")
