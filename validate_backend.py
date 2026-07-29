try:
    from app.main import app
    print("Backend import SUCCESS")
except Exception as e:
    import traceback
    print("Backend import FAILED")
    traceback.print_exc()
