from fastapi import FastAPI
import random

app = FastAPI(title="Partner Hospital FHIR API Mock")

@app.get("/beds")
async def get_beds():
    # Simulate random bed availability
    return {
        "icu_available": random.randint(0, 3),
        "general_available": random.randint(2, 10),
        "hospital_name": random.choice(["City General", "Saint Luke's", "Metro Health"]),
        "travel_time_min": random.randint(10, 35)
    }

if __name__ == "__main__":
    import uvicorn
    # Run on port 8002 to avoid conflict
    uvicorn.run(app, host="0.0.0.0", port=8002)
