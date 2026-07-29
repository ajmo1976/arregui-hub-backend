import time
import subprocess
import json

app_id = "d1y3yydvs5ktxr"
branch = "main"
expected_commit = "8f9e178f"

while True:
    cmd = ["aws", "amplify", "list-jobs", "--app-id", app_id, "--branch-name", branch, "--region", "us-east-1"]
    try:
        output = subprocess.check_output(cmd)
        data = json.loads(output)
        jobs = data.get("jobSummaries", [])
        if jobs:
            latest = jobs[0]
            # Check if this job corresponds to the latest commit
            if latest.get("commitId", "").startswith(expected_commit) or jobs[1].get("commitId", "").startswith(expected_commit):
                status = latest.get("status")
                if status == "SUCCEED":
                    print("\n[SUCCESS] Amplify frontend deployment completed!")
                    break
                elif status == "FAILED":
                    print("\n[ERROR] Amplify frontend deployment failed!")
                    break
                else:
                    print(".", end="", flush=True)
            else:
                print("w", end="", flush=True) # Waiting for job to appear
    except Exception as e:
        pass
    time.sleep(10)
