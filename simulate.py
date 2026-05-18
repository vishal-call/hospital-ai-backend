import requests
import time
import random
import db

def get_patient_id():
    conn = db.get_db()
    cur = conn.cursor()
    cur.execute("SELECT id FROM patients LIMIT 1")
    res = cur.fetchone()
    cur.close()
    conn.close()
    return res['id'] if res else None

def run_simulation():
    pid = get_patient_id()
    if not pid:
        print("No patients found. Run seed.py first!")
        return

    spo2 = 98
    hr = 80
    
    print(f"Starting simulation for Patient {pid}...")
    
    while True:
        # Simulate a gradual drop in SpO2 and rise in Heart Rate
        spo2 -= random.randint(1, 4)
        hr += random.randint(2, 8)
        
        # Reset if too low/high
        if spo2 < 70: spo2 = 98; hr = 80
        
        payload = {
            "patient_id": pid,
            "spo2": max(0, min(100, spo2)),
            "hr": hr,
            "bp_sys": random.randint(90, 140)
        }
        
        try:
            import os
            backend_url = os.getenv("BACKEND_URL")
            if not backend_url:
                port = os.getenv("PORT", "8000")
                backend_url = f"http://127.0.0.1:{port}"
            print(f"Sending Vitals to {backend_url}: SpO2={payload['spo2']}%, HR={payload['hr']}...")
            requests.post(f"{backend_url}/vitals", json=payload)
        except Exception as e:
            print(f"Error connecting to backend: {e}")
            
        time.sleep(15) # Update every 15 seconds

if __name__ == "__main__":
    run_simulation()
