import os
import json
import requests
from langchain_groq import ChatGroq
from langgraph.graph import StateGraph, END
from db import get_db
from dotenv import load_dotenv

load_dotenv()

llm = ChatGroq(model="llama-3.3-70b-versatile", api_key=os.getenv("GROQ_API_KEY"))

async def run_orchestrator(patient_id: str, score: float):
    # 1. Fetch Hospital State
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT * FROM wards")
    wards = cur.fetchall()
    
    # 2. Check for External Availability if ICU is Full
    external_beds = []
    icu_north = next((w for w in wards if w['name'] == 'ICU North'), None)
    
    if icu_north and icu_north['occupied_beds'] >= icu_north['total_beds']:
        cur.execute("SELECT * FROM partner_hospitals")
        partners = cur.fetchall()
        for p in partners:
            try:
                resp = requests.get(p['api_url'], timeout=2).json()
                external_beds.append(resp)
            except:
                continue

    # 3. Reasoning Prompt
    prompt = f"""
    SYSTEM: Hospital Resource Optimizer.
    DATA: Patient {patient_id} has score {score}. 
    WARDS: {json.dumps(wards)}
    EXTERNAL_AVAILABILITY: {json.dumps(external_beds)}
    
    TASK: If ICU is full and patient needs it, identify if we should:
    1. Transfer to another hospital.
    2. Step-down a stable patient (score < 3) from ICU to General.
    
    RETURN JSON ONLY: {{"action": "TRANSFER|STEP_DOWN|MONITOR", "reason": "..."}}
    """
    
    response = llm.invoke(prompt)
    
    # Clean up response if it contains markdown code blocks
    content = response.content.strip()
    if content.startswith("```json"):
        content = content[7:-3].strip()
    elif content.startswith("```"):
        content = content[3:-3].strip()
        
    try:
        decision = json.loads(content)
    except json.JSONDecodeError:
        # Fallback if LLM output is not perfect JSON
        decision = {"action": "MONITOR", "reason": "Error parsing agent decision."}
    
    # 3. Write Alert to DB for Human Approval
    cur.execute(
        "INSERT INTO alerts (patient_id, reasoning, action_suggested) VALUES (%s, %s, %s)",
        (patient_id, decision['reason'], json.dumps(decision))
    )
    conn.commit()
    cur.close()
    conn.close()
