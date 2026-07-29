import google.generativeai as genai
from app.core.config import settings

if __name__ == "__main__":
    genai.configure(api_key=settings.GEMINI_API_KEY)
    print("Listing models...")
    try:
        for m in genai.list_models():
            if 'generateContent' in m.supported_generation_methods:
                print(m.name)
    except Exception as e:
        print(f"Error: {e}")
