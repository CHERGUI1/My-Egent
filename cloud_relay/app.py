import gradio as gr
from main import app

# Mount FastAPI app onto Gradio's free server
demo = gr.mount_gradio_app(app, gr.Blocks(), path="/gradio")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app:app", host="0.0.0.0", port=7860)
