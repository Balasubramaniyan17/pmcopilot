# Deploying PM Job Copilot v7.0 on AWS

This build is configured for **multi-user public hosting on AWS** (EC2, Lightsail, App Runner, or ECS) with:
- **Product Manager, Program Manager & Project Manager** job filters across LinkedIn, Greenhouse, Ashby, Lever, Workable, SmartRecruiters, BuiltIn, TheMuse, and YC portals.
- **Per-user workspace isolation** (`X-User-Id` Sync Key) so each visitor has their own Profile Setup Form, Base Resume, Tailored PDFs, Self-Learning Q&A Memory Bank, and OpenAI/Anthropic API Key.
- **Health check endpoint** at `GET /api/health`.

---

## Option 1: Fastest — AWS EC2 (Ubuntu 24.04) + Docker Compose

1. Launch a `t3.small` (or `t3.medium`) Ubuntu EC2 instance and open inbound ports **22** (SSH), **80** (HTTP), **443** (HTTPS), and **8000** (or proxy 80/443 -> 8000 via Caddy/Nginx).
2. Upload and unzip `pm_job_copilot_aws_v7_0.zip` onto the instance:
   ```bash
   sudo apt-get update && sudo apt-get install -y docker.io docker-compose-v2 unzip
   sudo usermod -aG docker $USER
   unzip pm_job_copilot_aws_v7_0.zip -d pm_job_copilot
   cd pm_job_copilot
   sudo docker compose up -d --build
   ```
3. Verify it is live:
   ```bash
   curl http://127.0.0.1:8000/api/health
   ```
4. Open `http://<YOUR_EC2_PUBLIC_IP>:8000` in your browser.

### Adding Free HTTPS (Recommended for Chrome Extension + Public Users)
Point a domain (e.g., `jobs.yourdomain.com`) to your EC2 public IP, then install Caddy:
```bash
sudo apt-get install -y caddy
echo "jobs.yourdomain.com {
    reverse_proxy 127.0.0.1:8000
}" | sudo tee /etc/caddy/Caddyfile
sudo systemctl restart caddy
```
Caddy automatically provisions and renews a Let's Encrypt SSL certificate.

---

## Option 2: AWS App Runner / ECS (Container)
1. Push the Docker image to **Amazon ECR**.
2. Create an **AWS App Runner** service pointing to the ECR image with:
   - Port: `8000`
   - Health check path: `/api/health`
   - Note: App Runner containers have ephemeral disk, so for persistent user data across restarts, use EC2 + EBS volume (Option 1) or mount an EFS volume in ECS.

---

## Connecting Users to the Chrome Extension
1. Each user visits your hosted URL (e.g. `https://jobs.yourdomain.com`).
2. In **Tab 2**, they fill out their **One-Time Profile Setup Form** (name, email, phone, work auth, sponsorship, salary, education) and upload their base resume.
3. In **Tab 4**, they paste their own **OpenAI API Key** (stored privately under their Workspace Sync Key).
4. They load the `chrome_extension` folder in `chrome://extensions` (Developer Mode -> Load unpacked), click the extension icon, paste your **Server URL** and their **Profile Sync Key** from the dashboard header, and click **Save Connection & Reconnect**.
5. As they apply to jobs, the extension auto-fills forms from their profile and automatically learns any new answers for future applications.
