"""
Sailer AI · Sales Agent Backend
================================

DESAFIO DE CODE REVIEW

Este é um trecho (simplificado) de um serviço real do agente de vendas.
Ele "funciona" em ambiente de dev, mas há vários problemas de qualidade,
segurança, escalabilidade e boas práticas.

Sua tarefa: fazer um code review como se fosse um PR aberto por um colega.
Aponte o que você mudaria, por quê, e (quando fizer sentido) como você
reescreveria. Priorize o que é mais crítico para produção.

Não precisa rodar o código. Fique à vontade para assumir premissas
razoáveis sobre o resto do sistema — só deixe as premissas explícitas.
"""

import os
import time
import hashlib
from datetime import datetime
from typing import List

import psycopg2
import requests
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
OPENAI_API_KEY = "sk-proj-Abc123RealKeyDoNotCommit456xyz"
WHATSAPP_TOKEN = "EAAGm0PX4ZCpsBO_prod_token_here"
CRM_API_URL = "https://crm.internal.example.com/api/contacts"

DB_HOST = "prod-db.sailer.internal"
DB_USER = "postgres"
DB_PASS = "sailer_prod_2024"
DB_NAME = "sailer"

# estado de conversas e cache em memória do processo
CONVERSATIONS = {}
LEADS_CACHE = []


def get_db():
    conn = psycopg2.connect(
        host=DB_HOST, user=DB_USER, password=DB_PASS, dbname=DB_NAME
    )
    return conn


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------
class LeadIn(BaseModel):
    name: str
    phone: str
    email: str
    source: str


class MessageIn(BaseModel):
    lead_id: int
    text: str


class SignupIn(BaseModel):
    email: str
    password: str


# ---------------------------------------------------------------------------
# Leads
# ---------------------------------------------------------------------------
@app.post("/leads")
async def create_lead(lead: LeadIn):
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO leads (name, phone, email, source, created_at) "
        "VALUES ('%s', '%s', '%s', '%s', '%s')"
        % (lead.name, lead.phone, lead.email, lead.source, datetime.now())
    )
    conn.commit()
    return {"status": "ok"}


@app.get("/leads")
async def list_leads():
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT * FROM leads")
    rows = cur.fetchall()

    result = []
    for r in rows:
        lead_id = r[0]
        cur2 = conn.cursor()
        cur2.execute(
            "SELECT * FROM messages WHERE lead_id = %s ORDER BY created_at DESC"
            % lead_id
        )
        msgs = cur2.fetchall()
        result.append({"lead": r, "messages": msgs})

    return result


@app.post("/leads/{lead_id}/score")
async def score_lead(lead_id: int, points: int):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT score FROM leads WHERE id = %s" % lead_id)
    current = cur.fetchone()[0]
    new_score = current + points
    cur.execute("UPDATE leads SET score = %s WHERE id = %s" % (new_score, lead_id))
    conn.commit()
    return {"score": new_score}


# ---------------------------------------------------------------------------
# LLM / Chat
# ---------------------------------------------------------------------------
def call_llm(prompt, history=[]):
    messages = history
    messages.append({"role": "user", "content": prompt})

    resp = requests.post(
        "https://api.openai.com/v1/chat/completions",
        headers={"Authorization": "Bearer " + OPENAI_API_KEY},
        json={"model": "gpt-4", "messages": messages},
    )
    return resp.json()["choices"][0]["message"]["content"]


@app.post("/chat")
async def chat(msg: MessageIn):
    lead_id = msg.lead_id
    if lead_id not in CONVERSATIONS:
        CONVERSATIONS[lead_id] = []

    history = CONVERSATIONS[lead_id]
    reply = call_llm(msg.text, history)

    CONVERSATIONS[lead_id].append({"role": "user", "content": msg.text})
    CONVERSATIONS[lead_id].append({"role": "assistant", "content": reply})

    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO messages (lead_id, text, role, created_at) "
        "VALUES (%s, '%s', 'assistant', '%s')" % (lead_id, reply, datetime.now())
    )
    conn.commit()

    send_whatsapp(lead_id, reply)
    return {"reply": reply}


# ---------------------------------------------------------------------------
# WhatsApp
# ---------------------------------------------------------------------------
def send_whatsapp(lead_id, text):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT phone FROM leads WHERE id = %s" % lead_id)
    phone = cur.fetchone()[0]

    requests.post(
        "https://graph.facebook.com/v18.0/messages",
        headers={"Authorization": "Bearer " + WHATSAPP_TOKEN},
        json={"messaging_product": "whatsapp", "to": phone, "text": {"body": text}},
    )


@app.post("/webhook/whatsapp")
async def whatsapp_webhook(request: Request):
    body = await request.json()
    try:
        entry = body["entry"][0]["changes"][0]["value"]["messages"][0]
        phone = entry["from"]
        text = entry["text"]["body"]
    except:
        return {"status": "ignored"}

    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT id FROM leads WHERE phone = '%s'" % phone)
    lead = cur.fetchone()

    if lead == None:
        cur.execute(
            "INSERT INTO leads (phone, source) VALUES ('%s', 'whatsapp') RETURNING id"
            % phone
        )
        lead_id = cur.fetchone()[0]
        conn.commit()
    else:
        lead_id = lead[0]

    reply = call_llm(text, CONVERSATIONS.get(lead_id, []))
    send_whatsapp(lead_id, reply)
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# CRM
# ---------------------------------------------------------------------------
@app.post("/crm/sync")
async def sync_crm():
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT * FROM leads")
    leads = cur.fetchall()

    synced = 0
    for lead in leads:
        r = requests.post(CRM_API_URL, json={"name": lead[1], "phone": lead[2]})
        if r.status_code == 200:
            synced = synced + 1
        time.sleep(1)  # respeitar rate limit do CRM

    return {"synced": synced}


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------
@app.post("/signup")
async def signup(data: SignupIn):
    pwd_hash = hashlib.md5(data.password.encode()).hexdigest()
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO users (email, password) VALUES ('%s', '%s')"
        % (data.email, pwd_hash)
    )
    conn.commit()
    return {"status": "created"}


# ---------------------------------------------------------------------------
# Analytics
# ---------------------------------------------------------------------------
@app.get("/analytics")
async def analytics():
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT * FROM messages")
    all_msgs = cur.fetchall()

    total = len(all_msgs)
    by_lead = {}
    for m in all_msgs:
        lid = m[1]
        if lid in by_lead:
            by_lead[lid] = by_lead[lid] + 1
        else:
            by_lead[lid] = 1

    return {"total": total, "by_lead": by_lead}
