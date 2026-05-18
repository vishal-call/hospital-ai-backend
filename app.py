import os
from fastapi import FastAPI, BackgroundTasks
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel
from typing import Dict
from db import get_db
from agents import run_orchestrator, llm
from dotenv import load_dotenv
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from fpdf import FPDF
import io
import json
from datetime import datetime

load_dotenv()
app = FastAPI(title="HospitalAI API")

# Add CORS Middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"], # In production, replace with specific domains
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

class VitalsUpdate(BaseModel):
    patient_id: str
    spo2: int
    hr: int
    bp_sys: int

def calculate_score(vitals: VitalsUpdate):
    # Rule-based logic from PRD
    spo2_sub = 10 if vitals.spo2 < 80 else (7 if vitals.spo2 < 90 else 1)
    hr_sub = 8 if vitals.hr > 120 else 2
    # Simple weighted average for MVP
    return (spo2_sub * 0.7) + (hr_sub * 0.3)

@app.post("/vitals")
async def update_vitals(data: VitalsUpdate, background_tasks: BackgroundTasks):
    score = calculate_score(data)
    
    # Update Patient Score in DB and Insert Vitals History
    conn = get_db()
    cur = conn.cursor()
    
    # 1. Update Current Score
    cur.execute("UPDATE patients SET current_score = %s WHERE id = %s", (score, data.patient_id))
    
    # 2. Insert into Vitals History
    cur.execute("""
        INSERT INTO vitals (patient_id, spo2, hr, bp_sys) 
        VALUES (%s, %s, %s, %s)
    """, (data.patient_id, data.spo2, data.hr, data.bp_sys))
    
    # If score crosses threshold, trigger Agentic Orchestrator (only if no pending alerts exist)
    if score >= 7.0:
        # Check if there is already a pending alert for this patient to save Groq API limits
        cur.execute("SELECT COUNT(*) FROM alerts WHERE patient_id = %s AND status = 'PENDING'", (data.patient_id,))
        pending_count = cur.fetchone()[0]
        if pending_count == 0:
            background_tasks.add_task(run_orchestrator, data.patient_id, score)
    
    conn.commit()
    cur.close()
    conn.close()
    return {"status": "received", "score": score}

@app.get("/alerts")
async def get_alerts():
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT * FROM alerts ORDER BY created_at DESC LIMIT 50")
    alerts = cur.fetchall()
    cur.close()
    conn.close()
    return jsonable_encoder(alerts)

@app.get("/wards")
async def get_wards():
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT * FROM wards")
    wards = cur.fetchall()
    cur.close()
    conn.close()
    return jsonable_encoder(wards)

@app.get("/patients/{patient_id}/vitals")
async def get_patient_vitals(patient_id: str):
    conn = get_db()
    cur = conn.cursor()
    # Fetch last 20 readings for the trend
    cur.execute("""
        SELECT spo2, hr, bp_sys, recorded_at 
        FROM vitals 
        WHERE patient_id = %s 
        ORDER BY recorded_at DESC 
        LIMIT 20
    """, (patient_id,))
    vitals = cur.fetchall()
    cur.close()
    conn.close()
    return jsonable_encoder(vitals[::-1]) # Return in chronological order

@app.get("/patients")
async def get_patients():
    conn = get_db()
    cur = conn.cursor()
    # Join with wards to get the name
    cur.execute("""
        SELECT p.*, w.name as ward_name 
        FROM patients p 
        LEFT JOIN wards w ON p.ward_id = w.id
    """)
    patients = cur.fetchall()
    cur.close()
    conn.close()
    return jsonable_encoder(patients)

@app.get("/patients/{patient_id}/summary")
async def get_patient_summary(patient_id: str):
    conn = get_db()
    cur = conn.cursor()
    
    # 1. Fetch Patient Info
    cur.execute("SELECT * FROM patients WHERE id = %s", (patient_id,))
    patient = cur.fetchone()
    
    # 2. Fetch Recent Vitals
    cur.execute("SELECT spo2, hr, recorded_at FROM vitals WHERE patient_id = %s ORDER BY recorded_at DESC LIMIT 10", (patient_id,))
    vitals = cur.fetchall()
    
    cur.close()
    conn.close()
    
    if not patient or not vitals:
        return {"summary": "Insufficient data for AI analysis."}
        
    # 3. Call Groq for Summary
    # Convert vitals to JSON-safe format (datetimes to strings)
    vitals_json = []
    for v in vitals:
        vitals_json.append({
            "spo2": float(v['spo2']),
            "hr": int(v['hr']),
            "recorded_at": v['recorded_at'].strftime('%Y-%m-%d %H:%M:%S')
        })

    prompt = f"""
    SYSTEM: Clinical Summary Agent.
    PATIENT: Age {patient['age']}, Score {patient['current_score']}.
    HISTORY: {json.dumps(vitals_json)}
    
    TASK: Provide a 1-sentence clinical summary of the trend. Be concise and professional.
    """
    response = llm.invoke(prompt)
    return {"summary": response.content.strip()}

@app.patch("/alerts/{alert_id}/resolve")
async def resolve_alert(alert_id: str, status: str):
    conn = get_db()
    cur = conn.cursor()
    
    # 1. Update Alert Status
    cur.execute("UPDATE alerts SET status = %s, resolved_at = NOW() WHERE id = %s RETURNING patient_id, action_suggested", (status, alert_id))
    alert_info = cur.fetchone()
    
    if status == 'APPROVED' and alert_info:
        patient_id = alert_info['patient_id']
        action = alert_info['action_suggested'] # e.g. {"action": "STEP_DOWN", "target_ward_type": "GENERAL"}
        
        if action.get('action') == 'STEP_DOWN':
            # Find a General Ward with space
            cur.execute("SELECT id FROM wards WHERE type = 'GENERAL' AND occupied_beds < total_beds LIMIT 1")
            target_ward = cur.fetchone()
            
            if target_ward:
                new_ward_id = target_ward['id']
                # Get old ward to decrement
                cur.execute("SELECT ward_id FROM patients WHERE id = %s", (patient_id,))
                old_ward_id = cur.fetchone()['ward_id']
                
                # Execute Transfer
                cur.execute("UPDATE patients SET ward_id = %s WHERE id = %s", (new_ward_id, patient_id))
                cur.execute("UPDATE wards SET occupied_beds = occupied_beds - 1 WHERE id = %s", (old_ward_id,))
                cur.execute("UPDATE wards SET occupied_beds = occupied_beds + 1 WHERE id = %s", (new_ward_id,))
    
    conn.commit()
    cur.close()
    conn.close()
    return {"status": "updated_and_executed"}

@app.post("/simulate/spike")
async def simulate_spike(background_tasks: BackgroundTasks):
    # Triggers a critical event for the first patient
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT id FROM patients LIMIT 1")
    patient = cur.fetchone()
    if patient:
        # Send a critical vitals update
        data = VitalsUpdate(patient_id=str(patient['id']), spo2=72, hr=135, bp_sys=85)
        background_tasks.add_task(update_vitals, data, background_tasks)
    cur.close()
    conn.close()
    return {"status": "simulation_triggered"}

@app.post("/simulate/crisis")
async def simulate_crisis(background_tasks: BackgroundTasks):
    # The 'ICU Shuffle' Scenario
    conn = get_db()
    cur = conn.cursor()
    
    # 1. Ensure ICU is full
    cur.execute("UPDATE wards SET occupied_beds = total_beds WHERE type = 'ICU'")
    
    # 2. Add a stable patient in ICU (the step-down candidate)
    cur.execute("""
        INSERT INTO patients (name, age, ward_id, current_score) 
        VALUES ('Priya Patel (Stable)', 45, (SELECT id FROM wards WHERE type = 'ICU' LIMIT 1), 2.5)
        RETURNING id
    """)
    stable_id = cur.fetchone()['id']
    
    # 3. Add a critical patient in Emergency (the trigger)
    cur.execute("""
        INSERT INTO patients (name, age, ward_id, current_score) 
        VALUES ('Amit Kumar (Critical)', 68, (SELECT id FROM wards WHERE type = 'GENERAL' LIMIT 1), 8.5)
        RETURNING id
    """)
    critical_id = cur.fetchone()['id']
    
    conn.commit()
    
    # 4. Trigger Orchestrator for the critical patient
    background_tasks.add_task(run_orchestrator, str(critical_id), 8.5)
    
    cur.close()
    conn.close()
    return {"status": "crisis_initiated"}

@app.get("/logs")
async def get_logs():
    conn = get_db()
    cur = conn.cursor()
    # Fetch the raw reasoning from the alerts table
    cur.execute("SELECT reasoning, created_at FROM alerts ORDER BY created_at DESC LIMIT 10")
    logs = cur.fetchall()
    cur.close()
    conn.close()
    return jsonable_encoder(logs)

@app.get("/audit/export")
async def export_audit_pdf():
    conn = get_db()
    cur = conn.cursor()
    
    # Fetch alerts for the audit
    cur.execute("""
        SELECT a.created_at, p.name as patient_name, a.reasoning, a.status 
        FROM alerts a
        LEFT JOIN patients p ON a.patient_id = p.id
        ORDER BY a.created_at DESC
    """)
    alerts = cur.fetchall()
    
    # Create PDF
    pdf = FPDF()
    pdf.add_page()
    pdf.set_font("helvetica", 'B', 16)
    pdf.cell(200, 10, txt="HospitalAI Clinical Audit Trail", ln=True, align='C')
    pdf.set_font("helvetica", size=10)
    pdf.cell(200, 10, txt=f"Report Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}", ln=True, align='C')
    pdf.ln(10)
    
    pdf.set_font("helvetica", 'B', 12)
    pdf.cell(40, 10, "Timestamp", 1)
    pdf.cell(50, 10, "Patient", 1)
    pdf.cell(70, 10, "Action/Reasoning", 1)
    pdf.cell(30, 10, "Status", 1)
    pdf.ln()
    
    pdf.set_font("helvetica", size=9)
    for alert in alerts:
        timestamp = alert['created_at'].strftime('%H:%M:%S')
        patient = str(alert['patient_name'])[:20]
        reasoning = str(alert['reasoning'])[:40] + "..." if len(str(alert['reasoning'])) > 40 else str(alert['reasoning'])
        status = str(alert['status'])
        
        pdf.cell(40, 10, timestamp, 1)
        pdf.cell(50, 10, patient, 1)
        pdf.cell(70, 10, reasoning, 1)
        pdf.cell(30, 10, status, 1)
        pdf.ln()
    
    cur.close()
    conn.close()
    
    # Return as stream
    pdf_out = pdf.output()
    return StreamingResponse(
        io.BytesIO(pdf_out),
        media_type="application/pdf",
        headers={"Content-Disposition": "attachment; filename=hospital_audit_report.pdf"}
    )

@app.get("/system/test")
async def system_test():
    results = {}
    
    # 1. Test DB Connection
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute("SELECT 1")
        cur.close()
        conn.close()
        results["database"] = "CONNECTED"
    except Exception as e:
        results["database"] = f"ERROR: {str(e)}"
        
    # 2. Test Agent/LLM (Mock call or small check)
    try:
        from agents import llm
        # We won't actually call it to save tokens, just check if configured
        if os.getenv("GROQ_API_KEY"):
            results["agent_core"] = "READY"
        else:
            results["agent_core"] = "MISSING_API_KEY"
    except Exception as e:
        results["agent_core"] = f"ERROR: {str(e)}"
        
    # 3. Test Network Capacity
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM wards")
        count = cur.fetchone()[0]
        cur.close()
        conn.close()
        results["wards_configured"] = count
    except:
        results["wards_configured"] = 0
        
    return {"status": "success", "diagnostics": results}

@app.on_event("startup")
def startup_event():
    import threading
    
    # 1. Start Partner Hospital API on port 8002 in a daemon thread
    def run_partner_api():
        import uvicorn
        from partner_hospitals import app as partner_app
        # Run on localhost port 8002 so agents.py can fetch from localhost:8002/beds
        uvicorn.run(partner_app, host="127.0.0.1", port=8002, log_level="warning")
        
    print("🏥 Starting background Partner Hospital FHIR API Mock...")
    threading.Thread(target=run_partner_api, daemon=True).start()
    
    # 2. Start Vitals Simulator in a daemon thread
    def run_simulator_loop():
        import time
        from simulate import run_simulation
        # Give the API a moment to spin up
        time.sleep(3)
        print("🩸 Starting background Patient Vitals Simulator...")
        try:
            run_simulation()
        except Exception as e:
            print(f"Simulator error: {e}")
            
    threading.Thread(target=run_simulator_loop, daemon=True).start()

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)

