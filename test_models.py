import google.generativeai as genai

genai.configure(api_key="AIzaSyAhIVAx2PwmwKg72SUX8q5d8WqpzODKNc8")

for m in genai.list_models():
    print(m.name, " -> ", m.supported_generation_methods)
