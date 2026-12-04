import os
from html import escape

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

router = APIRouter(prefix="/legal", tags=["legal"], include_in_schema=False)

UPDATED = "4 December 2026"


def _vars():
    name = os.getenv("LEGAL_ENTITY_NAME", "Vaahi")
    email = os.getenv("SUPPORT_EMAIL", "")
    return {
        "name": escape(name),
        "contact": f'<a href="mailto:{escape(email)}">{escape(email)}</a>' if email else "the Contact support option in the Vaahi app",
        "officer": escape(os.getenv("GRIEVANCE_OFFICER_NAME", "the Grievance Officer")),
    }


PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title} - Vaahi</title>
<style>body{{font:16px/1.65 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;color:#1b2333;margin:0;background:#f7f8fb}}
main{{max-width:720px;margin:0 auto;padding:24px 20px 64px}}h1{{font-size:26px;margin:8px 0 4px}}h2{{font-size:18px;margin:28px 0 6px}}
p,li{{margin:6px 0}}.muted{{color:#5a6478;font-size:14px}}a{{color:#1F5EFF}}</style></head>
<body><main><h1>{title}</h1><p class="muted">Last updated {updated}</p>{body}</main></body></html>"""


def _page(title: str, body: str) -> HTMLResponse:
    return HTMLResponse(PAGE.format(title=title, updated=UPDATED, body=body))


@router.get("/privacy")
def privacy():
    v = _vars()
    return _page("Privacy Policy", f"""
<p>{v['name']} ("Vaahi", "we") runs a marketplace where people rent vehicles from each other. This policy explains what we collect, why, and the choices you have. By using Vaahi you agree to it.</p>
<h2>What we collect</h2>
<ul>
<li><b>Account:</b> your name, mobile number, optional email, and whether you rent, host, or both.</li>
<li><b>Driving licence (renters):</b> licence number, expiry date, and a photo of the licence, so we can check you may drive.</li>
<li><b>Vehicle documents (hosts):</b> photos of the vehicle, the registration certificate (RC), insurance copy and its expiry date.</li>
<li><b>Location:</b> your location while you use the app, to show vehicles near you, and the location you set for a vehicle.</li>
<li><b>Bookings and messages:</b> trip details, chat messages, ratings and reviews, condition photos you add, and problem reports.</li>
<li><b>Payments:</b> payment is handled by our payment partner. We keep the order and refund records, not your card or UPI details. Hosts give a UPI ID or bank account so we can pay them.</li>
<li><b>Device:</b> a push-notification token for your phone, and error reports when the app has a problem.</li>
</ul>
<h2>How we use it</h2>
<ul>
<li>To run bookings, payments, refunds and payouts.</li>
<li>To verify renters and vehicles, and to keep people safe.</li>
<li>To send you booking updates, reminders and messages.</li>
<li>To resolve disputes, prevent fraud, and meet legal duties.</li>
<li>To fix problems and improve the app.</li>
</ul>
<h2>Who sees it</h2>
<ul>
<li><b>The other person on your booking</b> sees your name, rating and what is needed to hand over the vehicle. Your licence photo and vehicle documents are <b>never</b> shown to other users. Only our review team sees them.</li>
<li><b>Vehicle photos</b> shown to renters have the number plate blurred. The original is shown to the person who has the vehicle booked.</li>
<li><b>Service providers</b> that process data for us: payments (Cashfree), cloud hosting and storage (Render, Supabase), maps and place search (Google), push notifications (Expo and Google Firebase), and SMS delivery for login codes. They may only use it to provide their service to us.</li>
<li><b>Authorities</b>, when the law requires it.</li>
</ul>
<p>We do not sell your personal data.</p>
<h2>How long we keep it</h2>
<p>We keep account data while your account is active. Licence photos and vehicle documents are deleted when you delete your account or replace them. Booking and payment records are kept for the period the law requires for accounts and tax, with your name removed once you delete your account.</p>
<h2>Your choices</h2>
<ul>
<li><b>Delete your account</b> any time in the app: Profile, then Delete account. This removes your personal details and documents. You cannot delete while a booking is confirmed or in progress, or while earnings are unpaid.</li>
<li><b>Correct or get a copy of your data</b> by contacting us.</li>
<li><b>Turn off notifications and location</b> in your phone settings.</li>
</ul>
<h2>Security</h2>
<p>Data travels over encrypted connections, and private documents are stored in access-controlled storage and opened only through short-lived links. No system is perfectly secure, so please keep your phone and login codes safe.</p>
<h2>Age</h2>
<p>Vaahi is for people aged 18 and over.</p>
<h2>Changes</h2>
<p>If we change this policy in a way that matters, we will tell you in the app.</p>
<h2>Contact and grievances</h2>
<p>Questions, requests, or complaints: contact {v['contact']}. Our Grievance Officer is {v['officer']}. We acknowledge complaints within 48 hours and aim to resolve them within 30 days.</p>
""")


@router.get("/terms")
def terms():
    v = _vars()
    return _page("Terms of Use", f"""
<p>These terms are between you and {v['name']} ("Vaahi", "we"). By creating an account or using the app, you agree to them.</p>
<h2>What Vaahi is</h2>
<p>Vaahi is a marketplace that connects vehicle owners ("hosts") with people who want to rent ("renters"). The rental agreement is between the host and the renter. Vaahi is not the owner of the vehicles and does not provide transport, insurance, or driving services.</p>
<h2>Who can use it</h2>
<ul>
<li>You must be 18 or older and give true information.</li>
<li>Renters must hold a valid driving licence for the vehicle type, approved in the app, that stays valid through the trip.</li>
<li>Hosts must own the vehicle or be allowed to rent it out, keep the RC and a valid insurance policy for it, and be able to prove it.</li>
</ul>
<h2>Bookings, prices and payments</h2>
<ul>
<li>The price you see includes the rental amount, a platform fee, and a refundable security deposit.</li>
<li>Payments are made in the app through our payment partner. Do not pay or take payment outside the app.</li>
<li>A pickup code in the booking is used to hand over the vehicle. Share it only at pickup.</li>
<li>The host holds the vehicle for you for a set time after the pickup time. If you do not collect it in that time, the host may mark you a no-show. You then lose the rental amount, and your security deposit is returned.</li>
</ul>
<h2>Cancellations and refunds</h2>
<ul>
<li><b>If you cancel before the trip starts,</b> you are refunded the full amount to your original payment method. Refunds can take a few days to appear.</li>
<li><b>If the host cancels,</b> you are refunded in full. Hosts who cancel often may have their listings reviewed.</li>
<li><b>If the host never starts your trip,</b> you are refunded in full automatically.</li>
<li>The platform fee is not refunded when a trip is completed or you are a no-show.</li>
</ul>
<h2>During the trip</h2>
<ul>
<li>Use the vehicle lawfully and carefully. Do not let anyone else drive it, use it for racing or commercial hire, or take it where it is not allowed.</li>
<li>Return it on time, in the same condition, with the same fuel or charge unless you agreed otherwise. Late returns may be recorded.</li>
<li>You are responsible for fines, tolls, and challans during your rental, and for damage caused by you.</li>
<li>Take photos of the vehicle at pickup and return in the app. They are used if there is a dispute.</li>
</ul>
<h2>Damage, problems and disputes</h2>
<p>Use Report a problem in the app. We review the booking, messages, and condition photos, and may ask for more. We try to be fair, but we are not an insurer and cannot guarantee any outcome. Insurance claims are between you, the host, and the insurer.</p>
<h2>Payouts to hosts</h2>
<p>A host earns the rental amount for finished trips. Payouts are made to the host's UPI ID or bank account after a short waiting period following the trip. We may hold or reverse a payout where there is fraud or an unresolved dispute.</p>
<h2>Things you must not do</h2>
<ul>
<li>Give false information, fake documents, or use someone else's account.</li>
<li>Harass others, or use chat to avoid in-app payment.</li>
<li>Misuse the app, interfere with its operation, or scrape it.</li>
</ul>
<p>We can suspend or remove accounts and listings that break these terms or put others at risk.</p>
<h2>Our responsibility</h2>
<p>We work to keep the app available and accurate, but we provide it "as is". To the extent the law allows, we are not responsible for losses caused by hosts, renters, or third parties, or for indirect losses. Our total liability to you for a booking is limited to the fees we received for it. Nothing here limits rights you have under Indian consumer law.</p>
<h2>Changes and law</h2>
<p>We may update these terms and will tell you in the app. These terms are governed by the laws of India, and disputes are subject to the courts at our registered place of business.</p>
<h2>Contact</h2>
<p>Questions or complaints: {v['contact']}.</p>
""")


@router.get("/delete-account")
def delete_account_page():
    v = _vars()
    return _page("Delete your Vaahi account", f"""
<p>You can delete your account and personal data yourself:</p>
<ol><li>Open the Vaahi app and sign in.</li><li>Go to <b>Profile</b>.</li><li>Tap <b>Delete account</b> and confirm.</li></ol>
<p><b>What is deleted:</b> your name, mobile number, email, driving licence and its photo, payout details, vehicle documents, notifications and push tokens. Your vehicles are removed from the app.</p>
<p><b>What we keep:</b> booking and payment records, with your name removed, for the period the law requires for accounts and tax.</p>
<p><b>When you cannot delete:</b> while a booking is confirmed or in progress, or while you have earnings not yet paid out. Finish or cancel those first.</p>
<p>If you cannot sign in, contact {v['contact']} from the number you registered with and we will delete the account for you.</p>
""")
