# /home/taylo/mcp-agent/mcp_server.py
import os
import asyncio
import json
import requests
import logging
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
import paho.mqtt.client as mqtt

from memory_manager import LocalMemoryManager
from offline_handler import set_connection_status, is_online, initialize_fallback_llm
from tools import calculator, pdf_extractor

# --- Configuration ---
DEVICE_ID = "RASPI5"
PI_IP = "192.168.1.70"
PI_PORT = 8000
COGNITION_CLIENT_URL = "[http://192.168.1.69:8001](http://192.168.1.69:8001)"
MQTT_BROKER_HOST = "192.168.1.69"
MQTT_BROKER_PORT = 1883

BASE_PROJECT_PATH = "/home/taylo/mcp-agent"
EXTRACT_MODEL_PATH = os.path.join(BASE_PROJECT_PATH, "models/LFM2-350M-Extract-Q4_K_M.gguf")
MATH_MODEL_PATH = os.path.join(BASE_PROJECT_PATH, "models/LFM2-350M-Math-Q4_K_M.gguf")
FALLBACK_MODEL_PATH = os.path.join(BASE_PROJECT_PATH, "models/LFM2-1.2B-Tool-GGUF-Q4_K_M.gguf")

CONTROL_TOPIC = f"agents/control/{DEVICE_ID}"
STATUS_TOPIC = f"agents/status/{DEVICE_ID}"

# --- Logging ---
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
logger = logging.getLogger("mcp_server")

# --- Tool Definitions ---
AVAILABLE_TOOLS = {
    "calculate": {
        "description": "Solves a mathematical problem expressed in natural language.",
        "schema": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
        "handler": calculator.calculate
    },
    "extract_data_from_pdf": {
        "description": "Extracts structured data from a PDF file based on a JSON schema.",
        "schema": {"type": "object", "properties": {"file_path": {"type": "string"}, "schema": {"type": "object"}}, "required": ["file_path", "schema"]},
        "handler": pdf_extractor.extract_data_from_pdf
    },
}

# --- Initialization ---
app = FastAPI()
memory_manager = LocalMemoryManager(device_id=DEVICE_ID, persist_directory=os.path.join(BASE_PROJECT_PATH, "chroma_db"))

class ToolExecutionRequest(BaseModel):
    params: dict
class MemoryAddRequest(BaseModel):
    text: str
    metadata: dict = None
class MemoryQueryRequest(BaseModel):
    query_text: str
    n_results: int = 5

# --- MQTT Client ---
def on_connect(client, userdata, flags, rc):
    if rc == 0:
        logger.info("Connected to MQTT Broker!")
        client.subscribe(CONTROL_TOPIC)
        client.publish(STATUS_TOPIC, json.dumps({"status": "online", "device_id": DEVICE_ID}), retain=True)
        set_connection_status(True)
    else:
        logger.error(f"Failed to connect to MQTT, return code {rc}")
        set_connection_status(False)

def on_disconnect(client, userdata, rc):
    logger.warning("Disconnected from MQTT Broker.")
    set_connection_status(False)

mqtt_client = mqtt.Client(client_id=DEVICE_ID)
mqtt_client.on_connect = on_connect
mqtt_client.on_disconnect = on_disconnect
lwt_payload = json.dumps({"status": "offline", "device_id": DEVICE_ID})
mqtt_client.will_set(STATUS_TOPIC, payload=lwt_payload, qos=1, retain=True)

# --- Background Tasks ---
async def register_with_cognition_client():
    registration_payload = {
        "device_id": DEVICE_ID,
        "address": f"http://{PI_IP}:{PI_PORT}",
        "tools": {k: {"description": v["description"], "schema": v["schema"]} for k, v in AVAILABLE_TOOLS.items()}
    }
    retry_delay = 5
    for attempt in range(5):
        if is_online():
            try:
                response = requests.post(f"{COGNITION_CLIENT_URL}/register", json=registration_payload, timeout=10)
                response.raise_for_status()
                logger.info(f"Successfully registered with Cognition Client.")
                return
            except requests.exceptions.RequestException as e:
                logger.warning(f"Registration attempt {attempt+1} failed: {e}. Retrying in {retry_delay}s...")
                await asyncio.sleep(retry_delay)
        else:
            logger.warning("Cannot register, offline. Will retry later.")
            await asyncio.sleep(60)

async def sync_memory_periodically():
    while True:
        await asyncio.sleep(60) # Sync every 60 seconds
        if not is_online():
            continue

        ids, records = memory_manager.get_unsynced_memories()
        if not ids:
            continue

        memories_to_sync =
        for i in range(len(ids)):
            memories_to_sync.append({
                "document": records["documents"][i],
                "metadata": records["metadatas"][i]
            })
        
        try:
            payload = {"memories": memories_to_sync}
            response = requests.post(f"{COGNITION_CLIENT_URL}/memory/sync", json=payload, timeout=15)
            if response.status_code == 200:
                logger.info(f"Successfully synced {len(ids)} memories.")
                memory_manager.mark_memories_as_synced(ids)
            else:
                logger.error(f"Failed to sync memories. Status: {response.status_code}")
        except requests.exceptions.RequestException as e:
            logger.error(f"Error while syncing memory: {e}")

# --- FastAPI Events ---
@app.on_event("startup")
async def startup_event():
    logger.info("MCP Server starting up...")
    # Initialize local models (lazy loaded)
    calculator.initialize_llm(MATH_MODEL_PATH)
    pdf_extractor.initialize_llm(EXTRACT_MODEL_PATH)
    initialize_fallback_llm(FALLBACK_MODEL_PATH)
    
    # Connect to MQTT
    try:
        mqtt_client.connect_async(MQTT_BROKER_HOST, MQTT_BROKER_PORT, 60)
        mqtt_client.loop_start()
    except Exception as e:
        logger.error(f"Could not connect to MQTT broker: {e}")
    
    # Start background tasks
    asyncio.create_task(register_with_cognition_client())
    asyncio.create_task(sync_memory_periodically())
    logger.info("Startup complete.")

@app.on_event("shutdown")
def shutdown_event():
    mqtt_client.publish(STATUS_TOPIC, json.dumps({"status": "offline", "device_id": DEVICE_ID}), retain=True)
    mqtt_client.loop_stop()
    mqtt_client.disconnect()

# --- API Endpoints ---
@app.get("/status")
async def get_status():
    return {"device_id": DEVICE_ID, "tools": list(AVAILABLE_TOOLS.keys()), "online": is_online()}

@app.post("/tools/{tool_name}")
async def execute_tool(tool_name: str, request: ToolExecutionRequest):
    if tool_name not in AVAILABLE_TOOLS:
        raise HTTPException(status_code=404, detail="Tool not found")
    
    logger.info(f"Executing tool '{tool_name}' with params: {request.params}")
    mqtt_client.publish(STATUS_TOPIC, json.dumps({"event": "tool_started", "tool": tool_name}))
    
    try:
        handler = AVAILABLE_TOOLS[tool_name]["handler"]
        result = handler(**request.params)
        mqtt_client.publish(STATUS_TOPIC, json.dumps({"event": "tool_finished", "tool": tool_name, "status": "success"}))
        return result
    except Exception as e:
        logger.error(f"Tool execution failed for {tool_name}: {e}", exc_info=True)
        mqtt_client.publish(STATUS_TOPIC, json.dumps({"event": "tool_finished", "tool": tool_name, "status": "failure", "error": str(e)}))
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/memory/add")
async def add_memory(request: MemoryAddRequest):
    success = memory_manager.add_memory(request.text, request.metadata)
    if not success:
        raise HTTPException(status_code=500, detail="Failed to add memory.")
    return {"status": "success"}

@app.post("/memory/query")
async def query_memory(request: MemoryQueryRequest):
    results = memory_manager.query_memory(request.query_text, request.n_results)
    return {"results": results}

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=PI_PORT)
