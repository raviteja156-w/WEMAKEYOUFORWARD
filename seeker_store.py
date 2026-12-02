"""Supabase-backed seeker accounts, profiles, resumes, applications and saved jobs."""
import json
import logging
from datetime import datetime, timezone
from db import get_db
import encryption as enc

log = logging.getLogger(__name__)

APPLICATION_STATUSES = ["Applied", "Shortlisted", "Interview", "Rejected"]
RESUME_TEMPLATES = [
 {"id":"modern","name":"Modern","blurb":"Bold header with an indigo accent."},
 {"id":"classic","name":"Classic","blurb":"Traditional serif layout."},
 {"id":"minimal","name":"Minimal","blurb":"Clean, spacious and simple."},]
PLANS=("free","premium")
PROFILE_SECTIONS=[
 {"key":"basic","label":"Basic Information","weight":25,"icon":"user-round"},
 {"key":"education","label":"Education Details","weight":20,"icon":"graduation-cap"},
 {"key":"skills","label":"Skills & Interests","weight":25,"icon":"sparkles"},
 {"key":"experience","label":"Work Experience","weight":20,"icon":"briefcase"},
 {"key":"additional","label":"Additional Details","weight":10,"icon":"list-plus"}]
_JSON_COLS=("education","experience","skills","interests")
def _one(table, **filters):
 try:
  q=get_db().table(table).select("*")
  for k,v in filters.items(): q=q.eq(k,v)
  rows=q.limit(1).execute().data or []
  return enc.decrypt_row(table,rows[0]) if rows else None
 except Exception as exc:
  log.warning("Supabase query on %s failed: %s", table, exc)
  return None
def _now(): return datetime.now(timezone.utc).isoformat()
def get_seeker(seeker_id): return _one("seekers",id=seeker_id) if seeker_id else None
def get_seeker_by_email(email): return _one("seekers",email=(email or "").lower())
def get_seeker_by_google_sub(sub): return _one("seekers",google_sub=sub)
def create_seeker(email,full_name="",password_hash=None,google_sub=None,is_demo=False):
 row=get_db().table("seekers").insert(enc.encrypt_row("seekers",{"email":email.lower(),"full_name":full_name,"password_hash":password_hash,"google_sub":google_sub,"is_demo":bool(is_demo)})).execute().data[0]
 sid=row["id"]
 get_db().table("seeker_profiles").upsert({"seeker_id":sid},on_conflict="seeker_id").execute()
 return sid
def update_seeker(seeker_id,**fields):
 allowed={"password_hash","google_sub","full_name","plan"}; values={k:v for k,v in fields.items() if k in allowed}
 if values: get_db().table("seekers").update(enc.encrypt_row("seekers",values)).eq("id",seeker_id).execute()
def touch_login(seeker_id): get_db().table("seekers").update({"last_login_at":_now()}).eq("id",seeker_id).execute()
def seeker_display(row):
 name=(row["full_name"] or "").strip() or row["email"].split("@")[0]; parts=[p for p in name.split() if p]
 return {"id":row["id"],"email":row["email"],"full_name":name,"first_name":parts[0] if parts else name,"initials":("".join(p[0] for p in parts[:2]) or name[:1]).upper(),"plan":row["plan"],"is_premium":row["plan"]=="premium"}
def get_profile(seeker_id):
 try:
  row=_one("seeker_profiles",seeker_id=seeker_id)
  if row is None:
   get_db().table("seeker_profiles").upsert({"seeker_id":seeker_id},on_conflict="seeker_id").execute(); row=_one("seeker_profiles",seeker_id=seeker_id)
 except Exception as exc:
  log.warning("get_profile db error for %s: %s", seeker_id, exc)
  row = None
 p=dict(row or {"seeker_id": seeker_id, "headline": "", "phone": "", "location": "", "education": [], "experience": [], "skills": [], "interests": [], "work_rights": "", "pref_job_type": "", "pref_work_mode": "", "pref_location": ""})
 for col in _JSON_COLS:
  val=p.get(col,[])
  if isinstance(val,str):
   try: val=json.loads(val or "[]")
   except ValueError: val=[]
  p[col]=val or []
 p["no_experience"]=bool(p.get("no_experience")); p["visible_to_employers"]=p.get("visible_to_employers",True) is not False; return p
def save_profile_fields(seeker_id,**fields):
 allowed={"headline","phone","location","education","experience","no_experience","skills","interests","pref_job_type","pref_work_mode","pref_location","work_rights","linkedin","portfolio","visible_to_employers"}
 values={k:v for k,v in fields.items() if k in allowed}
 for k in _JSON_COLS:
  if k in values and isinstance(values[k],str):
   try: values[k]=json.loads(values[k])
   except ValueError: values[k]=[]
 if "no_experience" in values: values["no_experience"]=bool(values["no_experience"])
 if "visible_to_employers" in values: values["visible_to_employers"]=bool(values["visible_to_employers"])
 if values:
  values["updated_at"]=_now(); values=enc.encrypt_row("seeker_profiles",values)
  try: get_db().table("seeker_profiles").update(values).eq("seeker_id",seeker_id).execute()
  except Exception as exc:   # column missing until migration_004 has been run -> save everything else
   if "visible_to_employers" in values and "visible_to_employers" in str(exc):
    values.pop("visible_to_employers"); get_db().table("seeker_profiles").update(values).eq("seeker_id",seeker_id).execute()
   else: raise
def profile_completion(seeker,profile):
 done={"basic":bool((seeker["full_name"] or "").strip() and profile["headline"] and profile["phone"] and profile["location"]),"education":bool(profile["education"]),"skills":len(profile["skills"])>=3,"experience":bool(profile["experience"]) or profile["no_experience"],"additional":bool(profile["work_rights"] and (profile["pref_location"] or profile["pref_job_type"] or profile["pref_work_mode"]))}
 sections=[{**s,"done":done[s["key"]]} for s in PROFILE_SECTIONS]; return sum(s["weight"] for s in sections if s["done"]),sections
def get_resume(seeker_id): return _one("seeker_resumes",seeker_id=seeker_id)
def save_resume(seeker_id,template,summary): get_db().table("seeker_resumes").upsert(enc.encrypt_row("seeker_resumes",{"seeker_id":seeker_id,"template":template,"summary":summary,"updated_at":_now()}),on_conflict="seeker_id").execute()
def resume_requirements(seeker,profile,resume):
 return [{"label":"Professional summary (40+ characters)","done":bool(resume and len(resume["summary"])>=40),"where":"resume"},{"label":"Headline & contact details","done":bool(profile["headline"] and profile["phone"] and profile["location"]),"where":"basic"},{"label":"Education or work experience","done":bool(profile["education"] or profile["experience"]),"where":"education"},{"label":"At least 3 skills","done":len(profile["skills"])>=3,"where":"skills"}]
def resume_status(seeker,profile,resume):
 if not resume:return "Not started"
 return "Completed" if all(r["done"] for r in resume_requirements(seeker,profile,resume)) else "In progress"
def get_applications(seeker_id): return [enc.decrypt_row("applications",r) for r in (get_db().table("applications").select("*").eq("seeker_id",seeker_id).order("applied_at",desc=True).order("id",desc=True).execute().data or [])]
def applied_job_ids(seeker_id): return {r["job_id"] for r in (get_db().table("applications").select("job_id").eq("seeker_id",seeker_id).execute().data or [])}
def add_application(seeker_id,job_id,cover_note=""):
 if get_db().table("applications").select("id").eq("seeker_id",seeker_id).eq("job_id",job_id).limit(1).execute().data:return False
 get_db().table("applications").insert(enc.encrypt_row("applications",{"seeker_id":seeker_id,"job_id":job_id,"cover_note":cover_note})).execute(); return True
def get_application(seeker_id,application_id): return _one("applications",id=application_id,seeker_id=seeker_id)
def set_application_status(seeker_id,application_id,status):
 if not _one("applications",id=application_id,seeker_id=seeker_id):return False
 get_db().table("applications").update({"status":status,"updated_at":_now()}).eq("id",application_id).eq("seeker_id",seeker_id).execute(); return True
def remove_application(seeker_id,application_id):
 if not _one("applications",id=application_id,seeker_id=seeker_id):return False
 get_db().table("applications").delete().eq("id",application_id).eq("seeker_id",seeker_id).execute(); return True
def saved_job_ids(seeker_id): return [r["job_id"] for r in (get_db().table("saved_jobs").select("job_id").eq("seeker_id",seeker_id).order("saved_at",desc=True).execute().data or [])]
def toggle_saved(seeker_id,job_id):
 row=_one("saved_jobs",seeker_id=seeker_id,job_id=job_id)
 if row: get_db().table("saved_jobs").delete().eq("seeker_id",seeker_id).eq("job_id",job_id).execute(); return False
 get_db().table("saved_jobs").insert({"seeker_id":seeker_id,"job_id":job_id}).execute(); return True
def format_date(value):
 try:
  d=datetime.strptime(value[:10],"%Y-%m-%d"); return f"{d.day} {d:%b %Y}"
 except (ValueError,TypeError): return value or ""
def delete_seeker_account(seeker_id):
 try:
  get_db().table("saved_jobs").delete().eq("seeker_id", seeker_id).execute()
  get_db().table("applications").delete().eq("seeker_id", seeker_id).execute()
  get_db().table("seeker_resumes").delete().eq("seeker_id", seeker_id).execute()
  get_db().table("seeker_profiles").delete().eq("seeker_id", seeker_id).execute()
  get_db().table("seekers").delete().eq("id", seeker_id).execute()
  return True
 except Exception as exc:
  log.error("Failed to delete seeker %s: %s", seeker_id, exc)
  return False
def reset_resume(seeker_id):
 try:
  get_db().table("seeker_resumes").update({"summary":"","template":"modern","updated_at":_now()}).eq("seeker_id",seeker_id).execute()
  return True
 except Exception as exc:
  log.error("Failed to reset resume for seeker %s: %s", seeker_id, exc)
  return False


def search_candidates(keyword="",location="",limit=12,offset=0):
 """Employer-side candidate search across all countries. Only profiles that opted in (visible_to_employers) are returned
 and no contact details are exposed (email / phone stay private)."""
 import geo
 try:
  q=get_db().table("seeker_profiles").select("*").order("updated_at",desc=True).limit(1500)
  try: rows=q.eq("visible_to_employers",True).execute().data or []
  except Exception: rows=q.execute().data or []     # migration_004 not applied yet: everyone is treated as visible
 except Exception as exc:
  log.warning("candidate search failed: %s",exc); return [],0
 words=[w for w in (keyword or "").lower().replace(","," ").split() if w]
 hits=[]
 for r in rows:
  if r.get("visible_to_employers") is False: continue
  p=enc.decrypt_row("seeker_profiles",r)
  for col in _JSON_COLS:
   val=p.get(col,[])
   if isinstance(val,str):
    try: val=json.loads(val or "[]")
    except ValueError: val=[]
   p[col]=val or []
  if not (p.get("headline") or p["skills"]): continue          # empty profiles are not useful to employers
  if location and not geo.location_matches(location,(p.get("location") or "")+", "+(p.get("pref_location") or "")): continue
  hay=" ".join([p.get("headline") or "",p.get("location") or "",*[str(s) for s in p["skills"]],*[str(s) for s in p["interests"]]]).lower()
  if words and not all(w in hay for w in words): continue
  hits.append(p)
 total=len(hits); page=hits[offset:offset+limit]
 if not page: return [],total
 ids=[p["seeker_id"] for p in page]
 try: srows={s["id"]:enc.decrypt_row("seekers",s) for s in (get_db().table("seekers").select("*").in_("id",ids).execute().data or [])}
 except Exception: srows={}
 out=[]
 for p in page:
  s=srows.get(p["seeker_id"]) or {}
  name=(s.get("full_name") or "").strip() or "Job seeker"
  parts=[x for x in name.split() if x]
  out.append({"id":p["seeker_id"],"name":name,"initials":("".join(x[0] for x in parts[:2]) or "?").upper(),
   "headline":p.get("headline") or "","location":p.get("location") or "","skills":[str(x) for x in p["skills"]][:8],
   "work_rights":p.get("work_rights") or "","pref_work_mode":p.get("pref_work_mode") or "","pref_job_type":p.get("pref_job_type") or "",
   "experience_count":len(p["experience"]),"no_experience":bool(p.get("no_experience")),"updated":(p.get("updated_at") or "")[:10]})
 return out,total
