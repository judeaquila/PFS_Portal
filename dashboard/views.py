import json
from django.shortcuts import get_object_or_404, render, redirect
from django.contrib.auth.decorators import login_required
from django.views.decorators.http import require_POST
from itertools import chain
from operator import attrgetter
from accounts.models import UserRole
from accounts.forms import AdminClientCreationForm
from common.decorators import role_required, mandatory_docs_required
from common.utils import get_required_document_types
from .forms import BaseUserProfileForm, ClientProfileForm, AmbassadorVerificationForm, ConsultantVerificationForm, AdminUserManagementForm, BusinessProfileForm, AvailabilityForm, TrainingVideoForm, TrainingAudioForm, TrainingDocumentForm
from django.contrib import messages
from .models import ClientDocument, ClientRegion, DocumentType, DocumentStatus, ActivityLog, LogCategory, ProductCategory, ClientProject, ClientPackage as PackageChoices, ActivityStatus, PaymentStatus, ProjectActivity, ProjectGroup, ActivityNote, AmbassadorProfile, AmbassadorAssignment, ConsultantProfile, Availability, Enquiry, TrainingVideo, TrainingAudio, TrainingDocument
from django.contrib.auth import get_user_model
from django.db.models import Q, Count, Max, F, Sum, OuterRef, Subquery
from django.utils import timezone
from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger
from django.db import transaction
from .signals import get_activities_for_package
from collections import defaultdict
from payments.models import Payment, PaymentRequest, AssessmentPackage, PackageType
from django.conf import settings
import requests
from decimal import Decimal
from payments.forms import HistoricalPaymentRequestForm
from examinations.models import ExamAttempt, Exam
from datetime import date, timedelta
import hmac
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST



User = get_user_model()


# Activity Log Helper Code
def create_activity_log(user, category, description):
    ActivityLog.objects.create(user=user, category=category, description=description)


# Start of Week for Availability Schedule
def get_monday(target_date=None):
    if not target_date:
        target_date = date.today()
    return target_date - timedelta(days=target_date.weekday())


# Dashboard Redirect
@login_required
def redirect_dashboard(request):
    user = request.user
    role = str(user.role)

    if role == UserRole.SUPER_ADMIN:
        return redirect("dashboard:super-admin-dashboard")
    
    elif role == UserRole.SUPERVISOR:
        return redirect("dashboard:supervisor-dashboard")
    
    elif role == UserRole.CONSULTANT:
        return redirect("dashboard:consultant-dashboard")
    
    elif role == UserRole.AMBASSADOR:
        return redirect("dashboard:ambassador-dashboard")

    elif role == UserRole.ASSOCIATE_1:
        return redirect("fda:associate-one-dashboard")

    elif role == UserRole.ASSOCIATE_2:
        return redirect("fda:associate-two-dashboard")

    elif role == UserRole.ASSOCIATE_3:
        return redirect("fda:associate-three-dashboard")

    elif role == UserRole.ASSOCIATE_4:
        return redirect("fda:associate-four-dashboard")

    elif role == UserRole.ASSOCIATE_5:
        return redirect("fda:associate-five-dashboard")
    
    elif role == UserRole.USER:
        return redirect("dashboard:user-dashboard")
    
    raise PermissionError("You do not have permission to access this page!")




@login_required
@role_required([UserRole.SUPER_ADMIN])
def superadmin_dashboard(request):
    """Admin dashboard featuring inline associate dispatches and client-consultant management."""

    # ==========================================
    # POST ACTIONS (INLINE ASSIGNMENTS)
    # ==========================================
    if request.method == "POST":
        action = request.POST.get("action")

        # --- ASSIGN / RE-ASSIGN FIELD ASSOCIATE ---
        if action == "assign_associate_request":
            assignment_id = request.POST.get("assignment_id")
            associate_id = request.POST.get("associate_id")

            if not associate_id:
                messages.error(request, "Please select an associate from the list before assigning.")
                return redirect("dashboard:super-admin-dashboard")

            assignment = get_object_or_404(AmbassadorAssignment, pk=assignment_id)
            ambassador_profile = get_object_or_404(AmbassadorProfile, user_id=associate_id)

            assignment.ambassador = ambassador_profile
            assignment.status = AmbassadorAssignment.TaskStatus.ASSIGNED
            assignment.cancellation_reason = None  # Reset cancellation flag
            assignment.save(update_fields=['ambassador', 'status', 'cancellation_reason'])

            client_name = assignment.client.business_name or assignment.client.get_full_name() or assignment.client.email
            messages.success(
                request, 
                f"Successfully assigned Associate {ambassador_profile.user.get_full_name()} to {client_name}."
            )
            return redirect("dashboard:super-admin-dashboard")

        # --- ASSIGN / CHANGE CONSULTANT ON CLIENT PROJECT ---
        elif action == "assign_project_consultant":
            project_id = request.POST.get("project_id")
            consultant_user_id = request.POST.get("consultant_user_id")

            project = get_object_or_404(ClientProject, pk=project_id)

            if consultant_user_id:
                consultant_user = get_object_or_404(User, pk=consultant_user_id, role=UserRole.CONSULTANT)
                project.assigned_consultant = consultant_user
                project.save(update_fields=['assigned_consultant'])

                client_name = project.client.business_name or project.client.get_full_name() or project.client.email
                messages.success(
                    request, 
                    f"Successfully assigned Consultant {consultant_user.get_full_name()} to project for {client_name}."
                )
            else:
                # Handle clearing consultant assignment
                project.assigned_consultant = None
                project.save(update_fields=['assigned_consultant'])
                messages.info(request, "Removed consultant assignment from project.")

            return redirect("dashboard:super-admin-dashboard")

    # ==========================================
    # FIELD ASSOCIATE REQUEST QUEUE (UNASSIGNED + CANCELLED)
    # ==========================================
    pending_associate_requests = AmbassadorAssignment.objects.filter(
        status__in=[
            AmbassadorAssignment.TaskStatus.UNASSIGNED,
            AmbassadorAssignment.TaskStatus.CANCELLED
        ]
    ).select_related('client', 'project', 'ambassador__user').order_by('-updated_at')

    # ==========================================
    # AVAILABLE AGENTS WITH ACTIVE WORKLOADS
    # ==========================================
    available_associates = User.objects.filter(
        role=UserRole.AMBASSADOR,
        ambassador_profile__is_active_field_agent=True
    ).annotate(
        active_task_count=Count(
            'ambassador_profile__assignments',
            filter=Q(ambassador_profile__assignments__status=AmbassadorAssignment.TaskStatus.ASSIGNED)
        )
    ).order_by('first_name')

    available_consultants = User.objects.filter(
        role=UserRole.CONSULTANT,
        consultant_profile__is_active_consultant=True
    ).annotate(
        active_case_count=Count('assigned_projects')
    ).order_by('first_name')

    # ==========================================
    # ACTIVE ASSIGNMENTS & CLIENT PROJECTS
    # ==========================================
    active_associate_assignments = AmbassadorAssignment.objects.filter(
        ambassador__isnull=False,
        status=AmbassadorAssignment.TaskStatus.ASSIGNED
    ).select_related('ambassador__user', 'client', 'project').order_by('-created_at')

    # Query all candidate projects prefetching related client documents to eliminate N+1 queries
    all_projects = ClientProject.objects.select_related(
        'client', 'assigned_consultant'
    ).prefetch_related(
        'activities', 
        'client__documents'
    ).order_by('-updated_at')

    # Filter projects list in-memory to include:
    # 1. Projects already assigned to a consultant
    # 2. Unassigned projects where all required client documents are uploaded & non-rejected
    client_projects_list = []
    for project in all_projects:
        client = project.client
        
        # Always include if already assigned
        if project.assigned_consultant_id:
            client_projects_list.append(project)
            continue

        # For unassigned projects, verify document completion
        client_required_types = set(get_required_document_types(client))
        
        # In-memory document evaluation (prevents extra database queries)
        uploaded_types = {
            doc.document_type for doc in client.documents.all()
            if doc.status != DocumentStatus.REJECTED
        }

        total_required = len(client_required_types)
        total_uploaded = len([code for code in client_required_types if code in uploaded_types])

        # Include unassigned client if fully uploaded
        if total_required > 0 and total_uploaded == total_required:
            client_projects_list.append(project)

    # ==========================================
    # KPI METRICS & RECENT LOGS
    # ==========================================
    recent_activity_logs = ActivityLog.objects.select_related('user').order_by('-timestamp')[:6]
    today = timezone.now().date()

    # Calculate metrics based on filtered projects
    unassigned_count = sum(1 for p in client_projects_list if p.assigned_consultant_id is None)

    metrics = {
        'active_clients': User.objects.filter(role=UserRole.USER, is_active=True).count(),
        'active_projects': len(client_projects_list),
        'unassigned_consultant_projects': unassigned_count,
        'total_ambassadors': AmbassadorProfile.objects.filter(is_active_field_agent=True).count(),
        'total_consultants': ConsultantProfile.objects.filter(is_active_consultant=True).count(),
        'pending_verifications': (
            AmbassadorProfile.objects.filter(verification_status=AmbassadorProfile.VerificationStatus.PENDING).count() +
            ConsultantProfile.objects.filter(verification_status=ConsultantProfile.VerificationStatus.PENDING).count()
        ),
        'pending_documents': ClientDocument.objects.filter(status=DocumentStatus.PENDING).count(),
        'delayed_activities': ProjectActivity.objects.filter(
            Q(activity_status=ActivityStatus.PAUSED) | 
            Q(activity_deadline__lt=today, activity_status__in=[ActivityStatus.ONGOING, ActivityStatus.NOT_STARTED])
        ).count(),
        'active_assignments': active_associate_assignments.count(),
        'pending_associate_requests_count': pending_associate_requests.count(),
    }

    recent_signups = AmbassadorProfile.objects.filter(
        verification_status=AmbassadorProfile.VerificationStatus.PENDING
    ).select_related('user').order_by('-id')[:5]


    # ------------------------------------------------------------------
    # WEEK RANGE & QUERY PARSING
    # ------------------------------------------------------------------
    try:
        week_offset = int(request.GET.get('week', 0))
        if week_offset not in (0, 1):
            week_offset = 0
    except (ValueError, TypeError):
        week_offset = 0

    today = timezone.now().date()
    # Calculate Monday of current week (weekday() returns 0 for Monday)
    current_monday = today - timedelta(days=today.weekday())
    selected_monday = current_monday + timedelta(weeks=week_offset)
    selected_sunday = selected_monday + timedelta(days=6)

    # ------------------------------------------------------------------
    # STAFF SCHEDULES & AVAILABILITY SLOTS
    # ------------------------------------------------------------------
    consult_available = Availability.objects.filter(
        user__role=UserRole.CONSULTANT,
        week_start_date=selected_monday
    ).select_related('user').order_by('weekday', 'start_time')

    associate_available = Availability.objects.filter(
        user__role=UserRole.AMBASSADOR,
        week_start_date=selected_monday
    ).select_related('user').order_by('weekday', 'start_time')

    consultants_availability = defaultdict(list)
    for slot in consult_available:
        consultants_availability[slot.user].append(slot)

    associates_availability = defaultdict(list)
    for slot in associate_available:
        associates_availability[slot.user].append(slot)

    context = {
        'metrics': metrics,
        'recent_signups': recent_signups,
        'client_projects_list': client_projects_list,
        'recent_projects': client_projects_list[:8],
        'recent_activity_logs': recent_activity_logs,

        # Week state & date bounds
        'week_offset': week_offset,
        'selected_monday': selected_monday,
        'selected_sunday': selected_sunday,

        # Staff Availability Data
        'consultants_availability': dict(consultants_availability),
        'associates_availability': dict(associates_availability),
        
        # Queues & Lists
        'pending_associate_requests': pending_associate_requests,
        'available_associates': available_associates,
        'available_consultants': available_consultants,
        'active_associate_assignments': active_associate_assignments,
    }

    return render(request, 'dashboards/super_admin.html', context)


@login_required
@role_required([UserRole.SUPER_ADMIN])
def admin_user_payment_history(request):
    """
    Superadmin view to monitor platform transactions (Payments & Payment Requests),
    filter by search query or status, review revenue aggregates, and execute CRUD operations.
    """
    if request.method == 'POST':
        action = request.POST.get('action')

        if action == 'create':
            user_id = request.POST.get('user_id')
            service_name = request.POST.get('service_name', '').strip()
            amount = request.POST.get('amount')
            note = request.POST.get('note', '').strip()

            if user_id and service_name and amount:
                client = get_object_or_404(User, id=user_id)
                PaymentRequest.objects.create(
                    user=client,
                    service_name=service_name,
                    amount=amount,
                    note=note,
                    created_by=request.user
                )
                messages.success(request, f"Custom payment request of GHS {amount} issued successfully.")
            else:
                messages.error(request, "Please fill in all required fields.")

        elif action == 'update':
            req_id = request.POST.get('request_id')
            payment_req = get_object_or_404(PaymentRequest, id=req_id)
            service_name = request.POST.get('service_name', '').strip()
            amount = request.POST.get('amount')
            note = request.POST.get('note', '').strip()

            if service_name and amount:
                payment_req.service_name = service_name
                payment_req.amount = amount
                payment_req.note = note
                payment_req.save()
                messages.success(request, f"Payment request ({payment_req.reference}) updated successfully.")
            else:
                messages.error(request, "Service name and amount are required.")

        elif action == 'delete':
            item_id = request.POST.get('request_id')
            
            # Check if it's a pending PaymentRequest
            payment_req = PaymentRequest.objects.filter(id=item_id, status=PaymentRequest.StatusType.PENDING).first()
            if payment_req:
                ref = payment_req.reference
                payment_req.delete()
                messages.success(request, f"Payment request ({ref}) deleted successfully.")
            else:
                # Otherwise, check if it's an unverified/pending Payment record
                payment = Payment.objects.filter(id=item_id, verified=False).first()
                if payment:
                    ref = payment.ref
                    payment.delete()
                    messages.success(request, f"Pending payment record ({ref}) deleted successfully.")
                else:
                    messages.error(request, "Transaction not found or cannot be deleted.")

        return redirect('dashboard:admin-user-payments')

    query = request.GET.get('q', '').strip()
    status_filter = request.GET.get('status', '').strip()

    # Fetch both standard payments and custom payment requests
    payments_qs = Payment.objects.select_related('user', 'package').all()
    requests_qs = PaymentRequest.objects.select_related('user', 'created_by').all()

    # Apply search filter if present
    if query:
        payments_qs = payments_qs.filter(
            Q(ref__icontains=query) |
            Q(email__icontains=query) |
            Q(business_name__icontains=query) |
            Q(user__first_name__icontains=query) |
            Q(user__last_name__icontains=query)
        )
        requests_qs = requests_qs.filter(
            Q(reference__icontains=query) |
            Q(service_name__icontains=query) |
            Q(user__email__icontains=query) |
            Q(user__first_name__icontains=query) |
            Q(user__last_name__icontains=query)
        )

    # Apply status filter
    if status_filter:
        if status_filter.lower() == 'success':
            payments_qs = payments_qs.filter(verified=True)
            requests_qs = requests_qs.filter(status=PaymentRequest.StatusType.PAID)
        elif status_filter.lower() == 'pending':
            payments_qs = payments_qs.filter(verified=False)
            requests_qs = requests_qs.filter(status=PaymentRequest.StatusType.PENDING)

    # Combine and sort unified transaction history by creation date
    combined_transactions = sorted(
        chain(payments_qs, requests_qs),
        key=attrgetter('created_at'),
        reverse=True
    )

    # Calculate global financial aggregates across all records
    all_payments = Payment.objects.all()
    all_requests = PaymentRequest.objects.all()

    rev_payments = all_payments.filter(verified=True).aggregate(total=Sum('amount'))['total'] or 0.00
    rev_requests = all_requests.filter(status=PaymentRequest.StatusType.PAID).aggregate(total=Sum('amount'))['total'] or 0.00
    total_revenue = rev_payments + rev_requests

    successful_count = all_payments.filter(verified=True).count() + all_requests.filter(status=PaymentRequest.StatusType.PAID).count()
    pending_count = all_payments.filter(verified=False).count() + all_requests.filter(status=PaymentRequest.StatusType.PENDING).count()
    total_transactions_count = all_payments.count() + all_requests.count()

    clients = User.objects.filter(role=UserRole.USER).order_by('first_name', 'email')

    context = {
        'payments': combined_transactions,
        'clients': clients,
        'query': query,
        'status_filter': status_filter,
        'total_revenue': total_revenue,
        'successful_count': successful_count,
        'pending_count': pending_count,
        'total_transactions_count': total_transactions_count,
    }
    return render(request, 'dashboards/superadmin_user_payments_history.html', context)


@login_required
@role_required([UserRole.SUPER_ADMIN])
def admin_create_payment_request(request):
    """View for superadmin to create, read, update, and delete custom client payment requests."""
    if request.method == 'POST':
        action = request.POST.get('action', 'create')

        if action == 'create':
            user_id = request.POST.get('user_id')
            service_name = request.POST.get('service_name', '').strip()
            amount = request.POST.get('amount')
            note = request.POST.get('note', '').strip()

            if user_id and service_name and amount:
                client = get_object_or_404(User, id=user_id)
                PaymentRequest.objects.create(
                    user=client,
                    service_name=service_name,
                    amount=amount,
                    note=note,
                    created_by=request.user
                )
                messages.success(request, f"Payment request of GHS {amount} issued to {client.get_full_name() or client.email}.")
            else:
                messages.error(request, "Please fill in all required fields.")

        elif action == 'update':
            req_id = request.POST.get('request_id')
            payment_req = get_object_or_404(PaymentRequest, id=req_id)
            service_name = request.POST.get('service_name', '').strip()
            amount = request.POST.get('amount')
            note = request.POST.get('note', '').strip()

            if service_name and amount:
                payment_req.service_name = service_name
                payment_req.amount = amount
                payment_req.note = note
                payment_req.save()
                messages.success(request, f"Payment request ({payment_req.reference}) updated successfully.")
            else:
                messages.error(request, "Service name and amount are required.")

        elif action == 'delete':
            req_id = request.POST.get('request_id')
            payment_req = get_object_or_404(PaymentRequest, id=req_id)
            ref = payment_req.reference
            payment_req.delete()
            messages.success(request, f"Payment request ({ref}) deleted successfully.")

        return redirect('dashboard:admin-create-payment-request')

    clients = User.objects.filter(role=UserRole.USER).order_by('first_name', 'email')
    payment_requests = PaymentRequest.objects.select_related('user', 'created_by').all().order_by('-created_at')

    context = {
        'clients': clients,
        'payment_requests': payment_requests,
    }
    return render(request, 'dashboards/superadmin_create_payment_request.html', context)



@login_required
@role_required([UserRole.SUPER_ADMIN])
def superadmin_ambassadors(request):
    """Renders comprehensive directory table managing all platform ambassador profiles with exam analytics."""
    
    # Subquery to retrieve the latest attempt score percentage for each associate
    latest_score_subquery = ExamAttempt.objects.filter(
        user=OuterRef('pk')
    ).order_by('-attempt_date').values('score_percentage')[:1]

    # Subquery to retrieve the latest attempt pass status
    latest_passed_subquery = ExamAttempt.objects.filter(
        user=OuterRef('pk')
    ).order_by('-attempt_date').values('passed')[:1]

    ambassadors_users = User.objects.filter(role=UserRole.AMBASSADOR).select_related(
        'ambassador_profile'
    ).annotate(
        assignment_count=Count('ambassador_profile__assignments', distinct=True),
        total_exam_attempts=Count('exam_attempts', distinct=True),
        latest_exam_score=Subquery(latest_score_subquery),
        latest_exam_passed=Subquery(latest_passed_subquery),
        has_passed_exam=Count('exam_attempts', filter=Q(exam_attempts__passed=True))
    ).order_by('-id')

    context = {
        'ambassadors': ambassadors_users
    }

    return render(request, 'dashboards/superadmin_ambassadors.html', context)


@login_required
@role_required([UserRole.SUPER_ADMIN])
def superadmin_consultants(request):
    """Renders comprehensive directory table managing all platform consultant profiles."""
    consultants = User.objects.filter(role=UserRole.CONSULTANT).select_related(
        'ambassador_profile'
    ).annotate(
        assignment_count=Count('ambassador_profile__assignments')
    ).order_by('-id')

    context = {
        'consultants': consultants
    }

    return render(request, 'dashboards/superadmin_consultants.html', context)


@login_required
@role_required([UserRole.SUPER_ADMIN])
def superadmin_process_verification(request, profile_id, action):
    """Processes verification assets against explicit design parameters."""
    if request.method == 'POST':
        target_user = get_object_or_404(User, id=profile_id)
        profile = get_object_or_404(AmbassadorProfile, user=target_user)
        
        # Enforce that documents exist before letting action execute
        if not profile.id_card or not profile.verification_selfie:
            messages.error(request, f"Cannot process verification: Associate {target_user.email} hasn't uploaded all files.")
            return redirect('dashboard:superadmin-ambassadors')
            
        if action == 'verify':
            profile.verification_status = AmbassadorProfile.VerificationStatus.APPROVED
            profile.is_active_field_agent = True
            profile.save()
            messages.success(request, f"Successfully verified account and authorized Associate {target_user.email}.")
            
        elif action == 'decline':
            profile.verification_status = AmbassadorProfile.VerificationStatus.DECLINED
            profile.is_active_field_agent = False
            profile.save()
            messages.warning(request, f"Declined verification credentials for {target_user.email}.")
            
    return redirect('dashboard:superadmin-ambassadors')



@login_required
@role_required([UserRole.SUPER_ADMIN])
def superadmin_consultant_verification(request, profile_id, action):
    """Processes verification assets against explicit design parameters."""
    if request.method == 'POST':
        target_user = get_object_or_404(User, id=profile_id)
        profile = get_object_or_404(ConsultantProfile, user=target_user)
        
        # Enforce that documents exist before letting action execute
        if not profile.id_card or not profile.verification_selfie:
            messages.error(request, f"Cannot process verification: Consultant {target_user.email} hasn't uploaded all files.")
            return redirect('dashboard:superadmin-consultants')
            
        if action == 'verify':
            profile.verification_status = ConsultantProfile.VerificationStatus.APPROVED
            profile.is_active_consultant = True
            profile.save()
            messages.success(request, f"Successfully verified account and authorized Consultant {target_user.email}.")
            
        elif action == 'decline':
            profile.verification_status = ConsultantProfile.VerificationStatus.DECLINED
            profile.is_active_consultant = False
            profile.save()
            messages.warning(request, f"Declined verification credentials for {target_user.email}.")
            
    return redirect('dashboard:superadmin-consultants')



@login_required
@role_required([UserRole.SUPER_ADMIN])
def admin_create_client_view(request):
    """Allows Superadmin to manually onboard a client and generate verified payment records."""
    
    if request.method == "POST":
        form = AdminClientCreationForm(request.POST)
        if form.is_valid():
            with transaction.atomic():
                # Save User Account
                user = form.save()
                raw_password = form.raw_password
                
                package_type = form.cleaned_data.get('package_type')
                custom_amount = form.cleaned_data.get('custom_amount')
                
                # PERPETUAL FIX: Reuse standard packages; only create new records for custom overrides
                if custom_amount or package_type == PackageType.CUSTOM:
                    package = AssessmentPackage.objects.create(
                        package_type=package_type,
                        custom_price=custom_amount if custom_amount else None
                    )
                else:
                    package, _ = AssessmentPackage.objects.get_or_create(
                        package_type=package_type,
                        custom_price__isnull=True,
                        custom_title__isnull=True
                    )

                # Create Verified Payment Record
                payment = Payment.objects.create(
                    user=user,
                    package=package,
                    business_name=user.business_name or f"{user.get_full_name()}'s Business",
                    amount=package.price,
                    email=user.email,
                    verified=True
                )

            # Store credentials in session for single-view retrieval
            request.session['created_client_info'] = {
                'email': user.email,
                'password': raw_password,
                'full_name': user.get_full_name(),
                'business_name': user.business_name,
                'package_title': package.title,
                'amount_paid': f"GHS {payment.amount}",
                'payment_ref': payment.ref
            }

            messages.success(request, f"Client account created successfully for {user.get_full_name()}!")
            return redirect("dashboard:admin-client-created-success")
    else:
        form = AdminClientCreationForm()

    context = {
        "form": form,
        "title": "Add New Client"
    }
    return render(request, "dashboards/superadmin_create_client.html", context)



@login_required
@role_required([UserRole.SUPER_ADMIN])
def admin_add_historical_payment_view(request, user_id):
    """Log past/historical payments for an existing user account."""
    target_user = get_object_or_404(User, id=user_id)
    
    if request.method == "POST":
        form = HistoricalPaymentRequestForm(request.POST)
        if form.is_valid():
            payment_req = form.save(user=target_user, created_by=request.user)
            messages.success(
                request, 
                f"Historical payment of GHS {payment_req.amount} logged for {target_user.get_full_name()}."
            )
            return redirect("dashboard:admin-user-detail", pk=target_user.pk)
    else:
        form = HistoricalPaymentRequestForm()

    context = {
        "form": form,
        "target_user": target_user,
        "title": f"Log Historical Payment - {target_user.get_full_name()}"
    }
    return render(request, "dashboards/superadmin_add_historical_payment.html", context)


@login_required
@role_required([UserRole.SUPER_ADMIN])
def admin_update_historical_payment_view(request, payment_id):
    """Update an existing historical payment record."""
    payment_req = get_object_or_404(PaymentRequest, id=payment_id)
    target_user = payment_req.user

    if request.method == "POST":
        form = HistoricalPaymentRequestForm(request.POST, instance=payment_req)
        if form.is_valid():
            payment_req = form.save(user=target_user, created_by=request.user)
            messages.success(
                request,
                f"Historical payment for {target_user.get_full_name()} updated successfully."
            )
            return redirect("dashboard:admin-user-detail", pk=target_user.pk)
    else:
        form = HistoricalPaymentRequestForm(instance=payment_req)

    context = {
        "form": form,
        "target_user": target_user,
        "payment_req": payment_req,
        "title": f"Edit Historical Payment - {target_user.get_full_name()}"
    }
    return render(request, "dashboards/superadmin_add_historical_payment.html", context)


@login_required
@role_required([UserRole.SUPER_ADMIN])
def admin_delete_historical_payment_view(request, payment_id):
    """Delete a historical payment record."""
    payment_req = get_object_or_404(PaymentRequest, id=payment_id)
    target_user = payment_req.user

    if request.method == "POST":
        payment_req.delete()
        messages.success(
            request,
            f"Historical payment record deleted successfully for {target_user.get_full_name()}."
        )
        return redirect("dashboard:admin-user-detail", pk=target_user.pk)

    context = {
        "payment_req": payment_req,
        "target_user": target_user,
        "title": f"Confirm Delete Payment - {target_user.get_full_name()}"
    }
    return render(request, "dashboards/superadmin_confirm_delete_payment.html", context)


@login_required
@role_required([UserRole.SUPER_ADMIN])
def admin_client_created_success_view(request):
    """Displays temporary account credentials immediately after manual client creation."""
    client_info = request.session.pop('created_client_info', None)
    
    if not client_info:
        return redirect("dashboard:admin-create-client")

    context = {
        "client_info": client_info,
    }
        
    return render(request, "dashboards/superadmin_client_success.html", context)



@login_required
@role_required([UserRole.SUPER_ADMIN])
def admin_user_list(request):
    """Lists all users with search by name/email/phone/business and filter by role."""
    query = request.GET.get('q', '').strip()
    role_filter = request.GET.get('role', '').strip()

    users = User.objects.all().order_by('-id')

    if query:
        users = users.filter(
            Q(email__icontains=query) |
            Q(first_name__icontains=query) |
            Q(last_name__icontains=query) |
            Q(business_name__icontains=query) |
            Q(whatsapp_number__icontains=query)
        )

    if role_filter:
        users = users.filter(role=role_filter)

    context = {
        'users': users,
        'query': query,
        'role_filter': role_filter,
    }
    return render(request, 'dashboards/superadmin_user_list.html', context)



@login_required
@role_required([UserRole.SUPER_ADMIN])
def admin_user_detail(request, pk):
    """
    Shows full account profile including attached profiles, exam history, 
    payment history, and complete client document review/audit workspace.
    """
    target_user = get_object_or_404(User, pk=pk)
    
    # ==========================================
    # EXAM & PAYMENT ANALYTICS
    # ==========================================
    exam_attempts = ExamAttempt.objects.filter(user=target_user).order_by('-attempt_date')
    latest_exam_attempt = exam_attempts.first()
    has_passed_exam = exam_attempts.filter(passed=True).exists()
    
    payments_manager = getattr(target_user, 'payments', None) or getattr(target_user, 'payment_set', None)
    onboarding_payments = payments_manager.select_related('package').all() if payments_manager else []
    custom_payments = PaymentRequest.objects.filter(user=target_user).order_by('-created_at')

    # ==========================================
    # CLIENT DOCUMENT AUDIT WORKSPACE DATA
    # ==========================================
    documents_data = []
    supplementary_documents = []
    active_projects = []

    if target_user.role == UserRole.USER or not target_user.role:
        client_docs = target_user.documents.all()
        active_projects = target_user.projects.all().order_by("-id")
        
        # Map uploaded documents into a dictionary mapping document types to lists of documents
        uploaded_dict = {}
        for doc in client_docs:
            if str(doc.document_type).upper() != str(DocumentType.SUPPLEMENTARY):
                key_clean = str(doc.document_type.value if hasattr(doc.document_type, 'value') else doc.document_type).upper()
                uploaded_dict.setdefault(key_clean, []).append(doc)
        
        # Dynamically resolve mandatory document keys for this specific client
        req_types = get_required_document_types(target_user)
        required_keys = [dt.value for dt in req_types] if req_types and hasattr(req_types[0], 'value') else req_types
        doc_choices_dict = dict(DocumentType.choices) if hasattr(DocumentType, 'choices') else {}

        def get_label_for_key(raw_key):
            if raw_key in doc_choices_dict:
                return doc_choices_dict[raw_key]
            return str(raw_key).replace('_', ' ').title()

        for type_key in required_keys:
            type_key_clean = str(type_key).upper()
            documents_data.append({
                'type_key': type_key_clean,
                'type_label': get_label_for_key(type_key_clean),
                'docs': uploaded_dict.get(type_key_clean, [])
            })

        # Fetch supplementary documents separately
        supplementary_documents = client_docs.filter(document_type=DocumentType.SUPPLEMENTARY).order_by('id')

    context = {
        'target_user': target_user,
        'ambassador_profile': getattr(target_user, 'ambassador_profile', None),
        'consultant_profile': getattr(target_user, 'consultantprofile', None),
        'onboarding_payments': onboarding_payments,
        'custom_payments': custom_payments,
        
        # Exam Analytics
        'exam_attempts': exam_attempts,
        'latest_exam_attempt': latest_exam_attempt,
        'has_passed_exam': has_passed_exam,
        
        # Client Document Audit Workspace Data
        'documents_data': documents_data,
        'supplementary_documents': supplementary_documents,
        'active_projects': active_projects,
    }
    return render(request, 'dashboards/superadmin_user_detail.html', context)


@login_required
@role_required([UserRole.SUPER_ADMIN])
def admin_process_document_action(request, doc_id):
    """
    POST route handling immediate validation switches targeting a ClientDocument row by Superadmin,
    allowing unlocking and changing status of previously approved documents.
    """
    if request.method == 'POST':
        document = get_object_or_404(ClientDocument, id=doc_id)
        action_type = request.POST.get('action_type')

        display_name = document.custom_title if document.document_type == DocumentType.SUPPLEMENTARY else document.get_document_type_display()

        if action_type == 'APPROVE':
            document.status = DocumentStatus.APPROVED
            document.rejection_reason = ""
            document.rejection_file = None
            document.save()
            
            ActivityLog.objects.create(
                user=document.client,
                category=LogCategory.SYSTEM,
                description=f"Superadmin verified and approved document '{display_name}'."
            )
            messages.success(request, f"Approved document: '{display_name}'.")

        elif action_type == 'REJECT':
            reason = request.POST.get('rejection_reason', '').strip()
            rejection_file = request.FILES.get('rejection_file')
            
            if not reason:
                messages.error(request, f"You must provide a rejection reason to flag '{display_name}' as rejected.")
                return redirect('dashboard:admin-user-detail', pk=document.client.id)
                
            document.status = DocumentStatus.REJECTED
            document.rejection_reason = reason
            if rejection_file:
                document.rejection_file = rejection_file
            document.save()
            
            ActivityLog.objects.create(
                user=document.client,
                category=LogCategory.SYSTEM,
                description=f"Superadmin flagged error on '{display_name}'. Revision requested."
            )
            messages.warning(request, f"Uploaded document for '{display_name}' flagged as rejected.")

        elif action_type == 'UNLOCK':
            document.status = DocumentStatus.PENDING
            document.rejection_reason = ""
            document.save()

            ActivityLog.objects.create(
                user=document.client,
                category=LogCategory.SYSTEM,
                description=f"Superadmin unlocked approved document '{display_name}' back to pending review."
            )
            messages.info(request, f"Document '{display_name}' has been unlocked and moved back to pending status.")

        return redirect('dashboard:admin-user-detail', pk=document.client.id)
        
    return redirect('dashboard:admin-user-list')


@login_required
@role_required([UserRole.SUPER_ADMIN])
def admin_initiate_client_project(request, client_id):
    """
    Audits and validates target account mandatory asset statuses, establishes the master 
    workspace model instance, and delegates task creation safely to the database layer for Superadmins.
    """
    client_user = get_object_or_404(User, id=client_id, role=UserRole.USER)

    # Confirm mandatory onboarding compliance assets are approved
    required_types = get_required_document_types(client_user)
    approved_core_count = client_user.documents.filter(
        document_type__in=required_types,
        status=DocumentStatus.APPROVED
    ).count()
    
    if approved_core_count < len(required_types):
        messages.error(
            request, 
            f"Cannot initialize project. This client has only {approved_core_count}/{len(required_types)} approved mandatory documents."
        )
        return redirect("dashboard:admin-user-detail", pk=client_user.id)
    
    # Prevent duplicate active projects on a single user profile
    if hasattr(client_user, 'project_file'):
        messages.warning(request, "An active project already exists for this client.")
        return redirect("dashboard:admin-project-board", project_id=client_user.project_file.id)

    # FORM OPERATIONS HANDLER
    if request.method == "POST":
        group = request.POST.get("group")
        client_package = request.POST.get("client_package")
        category = request.POST.get("category")
        region = request.POST.get("region")
        project_start_date = request.POST.get("project_start_date")
        product_names = request.POST.get("product_names", "")
        overall_project_notes = request.POST.get("overall_project_notes", "")
        
        try:
            with transaction.atomic():
                # Writing the project to the database triggers the post_save receiver cleanly
                project = ClientProject.objects.create(
                    client=client_user,
                    group=group,
                    client_package=client_package,
                    category=category,
                    region=region,
                    project_start_date=project_start_date,
                    product_names=product_names,
                    overall_project_notes=overall_project_notes,
                    assigned_consultant=request.user  # Or leave unassigned / assign as needed
                )

            messages.success(request, f"Project board activated successfully for {client_user.business_name or client_user.email}!")
            return redirect("dashboard:admin-project-board", project_id=project.id)

        except Exception as e:
            messages.error(request, f"Project initiation failure: {str(e)}")
            return redirect("dashboard:admin-initiate-project", client_id=client_user.id)

    # DATA PRESENTATION PROCESSING
    frontend_blueprints = {
        choice_key: get_activities_for_package(choice_key)
        for choice_key, _ in PackageChoices.choices
    }

    context = {
        "target_client": client_user,
        "groups": ProjectGroup.choices,
        "packages": PackageChoices.choices,
        "categories": ProductCategory.choices,
        "regions": ClientRegion.choices,
        "blueprints_json": json.dumps(frontend_blueprints),
    }
    return render(request, "dashboards/superadmin_initiate_project.html", context)


@login_required
@role_required([UserRole.SUPER_ADMIN])
def admin_project_service_board(request, project_id):
    """
    Renders the dedicated superadmin macro-level workflow control engine for a single client project file.
    """
    project = get_object_or_404(
        ClientProject.objects.select_related('client', 'assigned_consultant').prefetch_related('activities'),
        id=project_id
    )

    if request.method == "POST":
        action = request.POST.get('action')

        # Add new subitem
        if action == "add_subitem":
            name = request.POST.get('activity_name')
            if name:
                ProjectActivity.objects.create(
                    project=project,
                    activity_name=name
                )
        
        # Add a note
        elif action == "add_note":
            activity_id = request.POST.get('activity_id')
            text = request.POST.get('note_text')
            if activity_id and text:
                activity = ProjectActivity.objects.get(id=activity_id, project=project)
                ActivityNote.objects.create(activity=activity, note_text=text)

        # Update Payment Status
        elif action == "update_payment":
            activity_id = request.POST.get('activity_id')
            val = request.POST.get('status_value')
            if activity_id and val:
                act = ProjectActivity.objects.get(id=activity_id, project=project)
                act.payment_status = val
                act.save()

        # Update Activity Status
        elif action == "update_activity_status":
            activity_id = request.POST.get('activity_id')
            val = request.POST.get('status_value')
            if activity_id and val:
                act = ProjectActivity.objects.get(id=activity_id, project=project)
                act.activity_status = val
                act.save()

        return redirect('dashboard:admin-project-board', project_id=project.id)
    
    context = {
        'project': project,
        'payment_choices': PaymentStatus.choices,
        'activity_choices': ActivityStatus.choices,
    }
    
    return render(request, 'dashboards/superadmin_project_board.html', context)



@login_required
@role_required([UserRole.SUPER_ADMIN])
def admin_user_update(request, pk):
    """
    Dynamically loads and saves both the User model form 
    and the matching Role Profile form (Ambassador or Consultant).
    """
    target_user = get_object_or_404(User, pk=pk)
    
    user_form = AdminUserManagementForm(
        request.POST or None, 
        request.FILES or None, 
        instance=target_user
    )

    consultant_form = None
    ambassador_form = None
    profile_form = None


    if target_user.role == UserRole.AMBASSADOR:
        profile_instance, _ = AmbassadorProfile.objects.get_or_create(user=target_user)
        ambassador_form = AmbassadorVerificationForm(
            request.POST or None, 
            request.FILES or None, 
            instance=profile_instance
        )
        profile_form = ambassador_form

    elif target_user.role == UserRole.CONSULTANT:
        profile_instance, _ = ConsultantProfile.objects.get_or_create(user=target_user)
        consultant_form = ConsultantVerificationForm(
            request.POST or None, 
            request.FILES or None, 
            instance=profile_instance
        )
        profile_form = consultant_form

    if request.method == 'POST':
        user_valid = user_form.is_valid()
        profile_valid = profile_form.is_valid() if profile_form else True

        if user_valid and profile_valid:
            with transaction.atomic():
                saved_user = user_form.save()
                
                # Check if the admin changed the role during update and create missing profile
                if saved_user.role == UserRole.AMBASSADOR:
                    AmbassadorProfile.objects.get_or_create(user=saved_user)
                elif saved_user.role == UserRole.CONSULTANT:
                    ConsultantProfile.objects.get_or_create(user=saved_user)

                if profile_form:
                    profile_form.save()

            messages.success(request, f"Account details for {target_user.email} updated successfully.")
            
            return redirect('dashboard:admin-user-detail', pk=target_user.pk)

    context = {
        'target_user': target_user,
        'user_form': user_form,
        'consultant_form': consultant_form,
        'ambassador_form': ambassador_form,
    }
    return render(request, 'dashboards/superadmin_user_edit.html', context)


@login_required
@role_required([UserRole.SUPER_ADMIN])
@require_POST
def admin_user_toggle_active(request, pk):
    """Safely toggles active status to enable/disable user accounts without deleting records."""
    target_user = get_object_or_404(User, pk=pk)
    
    if target_user == request.user:
        messages.error(request, "You cannot deactivate your own administrative account.")
        return redirect('dashboard:admin-user-list')

    target_user.is_active = not target_user.is_active
    target_user.save()

    action = "activated" if target_user.is_active else "deactivated"
    messages.info(request, f"Account for {target_user.email} has been {action}.")
    return redirect('dashboard:admin-user-list')


@login_required
@role_required([UserRole.SUPER_ADMIN])
def admin_user_delete(request, pk):
    """Permanently deletes a user account and cascading profile media."""
    target_user = get_object_or_404(User, pk=pk)

    if request.method == 'POST':
        if target_user == request.user:
            messages.error(request, "You cannot delete your own administrative account.")
            return redirect('dashboard:admin-user-list')

        email = target_user.email
        target_user.delete()
        messages.success(request, f"User '{email}' permanently removed from system.")
        return redirect('dashboard:admin-user-list')

    return render(request, 'dashboards/superadmin_user_confirm_delete.html', {'target_user': target_user})


@login_required
@role_required([UserRole.SUPER_ADMIN])
def admin_review_client_portfolio(request, client_id):
    """
    Renders an exclusive review audit workspace tracking single client assets
    coupled with contextual sequential pagination indexing fields.
    """

    client = get_object_or_404(User, id=client_id, role=UserRole.USER)
    client_docs = client.documents.all()

    active_projects = client.projects.all().order_by("-id")
    
    uploaded_dict = {
        doc.document_type: doc for doc in client_docs 
        if doc.document_type != DocumentType.SUPPLEMENTARY
    }
    
    documents_data = []
    for type_key, type_label in DocumentType.choices:
        if type_key == DocumentType.SUPPLEMENTARY:
            continue
        documents_data.append({
            'type_key': type_key,
            'type_label': type_label,
            'doc': uploaded_dict.get(type_key, None)
        })

    supplementary_documents = client_docs.filter(document_type=DocumentType.SUPPLEMENTARY).order_by('id')

    # 3. Queue Switcher Calculation Pipeline
    master_queue_ids = list(
        User.objects.filter(role='USER').order_by('-id').values_list('id', flat=True)
    )
    
    try:
        current_idx = master_queue_ids.index(client.id)
        prev_client_id = master_queue_ids[current_idx - 1] if current_idx > 0 else None
        next_client_id = master_queue_ids[current_idx + 1] if current_idx < len(master_queue_ids) - 1 else None
        queue_position = current_idx + 1
    except ValueError:
        prev_client_id = None
        next_client_id = None
        queue_position = 1

    context = {
        'client': client,
        'documents_data': documents_data,
        'supplementary_documents': supplementary_documents,
        'active_projects': active_projects,
        'prev_client_id': prev_client_id,
        'next_client_id': next_client_id,
        'queue_position': queue_position,
        'total_queue_count': len(master_queue_ids),
    }
    return render(request, "dashboards/superadmin_audit_client.html", context)


@login_required
@role_required([UserRole.SUPER_ADMIN])
def training_videos_view(request):
    if request.method == "POST":
        form = TrainingVideoForm(request.POST, request.FILES)
        if form.is_valid():
            video = form.save(commit=False)
            video.uploaded_by = request.user
            video.save()
            messages.success(request, f'Training video "{video.title}" uploaded successfully.')
            return redirect("dashboard:training-videos")
        messages.warning(request, "Please fix the errors in the upload form below.")
    else:
        form = TrainingVideoForm(initial={"is_published": True})

    videos = TrainingVideo.objects.select_related("uploaded_by").all()

    context = {
        "form": form,
        "videos": videos,
    }
    return render(request, "dashboards/training_videos.html", context)


@login_required
@role_required([UserRole.SUPER_ADMIN])
def training_video_detail(request, pk):
    video = get_object_or_404(
        TrainingVideo.objects.select_related("uploaded_by"), pk=pk
    )
    context = {
        "video": video,
    }
    return render(request, "dashboards/training_video_detail.html", context)


@login_required
@role_required([UserRole.SUPER_ADMIN])
def training_video_edit(request, pk):
    video = get_object_or_404(TrainingVideo, pk=pk)
    old_file = video.video_file

    if request.method == "POST":
        form = TrainingVideoForm(request.POST, request.FILES, instance=video)
        if form.is_valid():
            updated_video = form.save()
            # Clean up old file if a new video file replaced it
            if "video_file" in request.FILES and old_file and old_file != updated_video.video_file:
                old_file.delete(save=False)
            messages.success(request, f'Training video "{updated_video.title}" updated.')
            return redirect("dashboard:training-videos")
        messages.warning(request, "Please fix the errors below.")
    else:
        form = TrainingVideoForm(instance=video)

    context = {
        "form": form,
        "video": video,
    }
    return render(request, "dashboards/training_video_edit.html", context)


@login_required
@role_required([UserRole.SUPER_ADMIN])
def training_video_delete(request, pk):
    video = get_object_or_404(TrainingVideo, pk=pk)

    if request.method == "POST":
        title = video.title
        if video.video_file:
            video.video_file.delete(save=False)
        video.delete()
        messages.success(request, f'Training video "{title}" deleted.')
        return redirect("dashboard:training-videos")

    context = {
        "video": video,
    }
    return render(request, "dashboards/training_video_confirm_delete.html", context)


@login_required
@role_required([UserRole.SUPER_ADMIN])
def training_audios_view(request):
    if request.method == "POST":
        form = TrainingAudioForm(request.POST, request.FILES)
        if form.is_valid():
            audio = form.save(commit=False)
            audio.uploaded_by = request.user
            audio.save()
            messages.success(request, f'Training audio "{audio.title}" uploaded successfully.')
            return redirect("dashboard:training-audios")
        messages.warning(request, "Please fix the errors in the upload form below.")
    else:
        form = TrainingAudioForm(initial={"is_published": True})

    audios = TrainingAudio.objects.select_related("uploaded_by").all()

    context = {
        "form": form,
        "audios": audios,
    }

    return render(request, "dashboards/training_audios.html", context)


@login_required
@role_required([UserRole.SUPER_ADMIN])
def training_audio_detail(request, pk):
    audio = get_object_or_404(
        TrainingAudio.objects.select_related("uploaded_by"), pk=pk
    )
    context = {
        "audio": audio,
    }
    return render(request, "dashboards/training_audio_detail.html", context)


@login_required
@role_required([UserRole.SUPER_ADMIN])
def training_audio_edit(request, pk):
    audio = get_object_or_404(TrainingAudio, pk=pk)
    old_file = audio.audio_file

    if request.method == "POST":
        form = TrainingAudioForm(request.POST, request.FILES, instance=audio)
        if form.is_valid():
            updated_audio = form.save()
            if "audio_file" in request.FILES and old_file and old_file != updated_audio.audio_file:
                old_file.delete(save=False)
            messages.success(request, f'Training audio "{updated_audio.title}" updated.')
            return redirect("dashboard:training-audios")
        messages.warning(request, "Please fix the errors below.")
    else:
        form = TrainingAudioForm(instance=audio)

    context = {
        "form": form,
        "audio": audio,
    }
    return render(request, "dashboards/training_audio_edit.html", context)


@login_required
@role_required([UserRole.SUPER_ADMIN])
def training_audio_delete(request, pk):
    audio = get_object_or_404(TrainingAudio, pk=pk)

    if request.method == "POST":
        title = audio.title
        if audio.audio_file:
            audio.audio_file.delete(save=False)
        audio.delete()
        messages.success(request, f'Training audio "{title}" deleted.')
        return redirect("dashboard:training-audios")
    
    context = {
        "audio": audio,
    }
    return render(request, "dashboards/training_audio_confirm_delete.html", context)


@login_required
@role_required([UserRole.SUPER_ADMIN])
def training_documents_view(request):
    if request.method == "POST":
        form = TrainingDocumentForm(request.POST, request.FILES)
        if form.is_valid():
            doc = form.save(commit=False)
            doc.uploaded_by = request.user
            doc.save()
            messages.success(request, f'Training document "{doc.title}" uploaded successfully.')
            return redirect("dashboard:training-documents")
        messages.warning(request, "Please fix the errors in the upload form below.")
    else:
        form = TrainingDocumentForm(initial={"is_published": True})

    documents = TrainingDocument.objects.select_related("uploaded_by").all()

    context = {
        "form": form,
        "documents": documents,
    }
    return render(request, "dashboards/training_documents.html", context)


@login_required
@role_required([UserRole.SUPER_ADMIN])
def training_document_detail(request, pk):
    document = get_object_or_404(
        TrainingDocument.objects.select_related("uploaded_by"), pk=pk
    )
    context = {
        "document": document,
    }
    return render(request, "dashboards/training_document_detail.html", context)


@login_required
@role_required([UserRole.SUPER_ADMIN])
def training_document_edit(request, pk):
    document = get_object_or_404(TrainingDocument, pk=pk)
    old_file = document.document_file

    if request.method == "POST":
        form = TrainingDocumentForm(request.POST, request.FILES, instance=document)
        if form.is_valid():
            updated_doc = form.save()
            if "document_file" in request.FILES and old_file and old_file != updated_doc.document_file:
                old_file.delete(save=False)
            messages.success(request, f'Training document "{updated_doc.title}" updated.')
            return redirect("dashboard:training-documents")
        messages.warning(request, "Please fix the errors below.")
    else:
        form = TrainingDocumentForm(instance=document)

    context = {
        "form": form,
        "document": document,
    }
    return render(request, "dashboards/training_document_edit.html", context)


@login_required
@role_required([UserRole.SUPER_ADMIN])
def training_document_delete(request, pk):
    document = get_object_or_404(TrainingDocument, pk=pk)

    if request.method == "POST":
        title = document.title
        if document.document_file:
            document.document_file.delete(save=False)
        document.delete()
        messages.success(request, f'Training document "{title}" deleted.')
        return redirect("dashboard:training-documents")

    context = {
        "document": document,
    }

    return render(request, "dashboards/training_document_confirm_delete.html", context)







# ****************************************************** SUPERVISOR DASHBOARD ************************************************** #
# ****************************************************************************************************************************** #

@login_required
@role_required([UserRole.SUPERVISOR, UserRole.ASSOCIATE_3, UserRole.ASSOCIATE_2])
def supervisor_dashboard(request):
    """
    Supervisor operational dashboard.
    Handles field associate assignments and displays high-level team metrics.
    """
    if request.method == "POST":
        action = request.POST.get("action")

        if action == "assign_associate_request":
            assignment_id = request.POST.get("assignment_id")
            associate_id = request.POST.get("associate_id")

            if not associate_id:
                messages.error(request, "Please select an associate before assigning.")
                return redirect("dashboard:supervisor-dashboard")

            assignment = get_object_or_404(AmbassadorAssignment, pk=assignment_id)
            ambassador_profile = get_object_or_404(AmbassadorProfile, user_id=associate_id)

            assignment.ambassador = ambassador_profile
            assignment.status = AmbassadorAssignment.TaskStatus.ASSIGNED
            assignment.cancellation_reason = None
            assignment.save(update_fields=['ambassador', 'status', 'cancellation_reason'])

            client_name = (
                assignment.client.business_name
                or assignment.client.get_full_name()
                or assignment.client.email
            )
            messages.success(
                request,
                f"Assigned Associate {ambassador_profile.user.get_full_name()} to {client_name}."
            )
            return redirect("dashboard:supervisor-dashboard")

    # Queue of requests needing assignment
    pending_associate_requests = AmbassadorAssignment.objects.filter(
        status__in=[
            AmbassadorAssignment.TaskStatus.UNASSIGNED,
            AmbassadorAssignment.TaskStatus.CANCELLED,
        ]
    ).select_related('client', 'project', 'ambassador__user').order_by('-updated_at')

    # Available agents and current workloads
    available_associates = User.objects.filter(
        role=UserRole.AMBASSADOR,
        ambassador_profile__is_active_field_agent=True
    ).annotate(
        active_task_count=Count(
            'ambassador_profile__assignments',
            filter=Q(ambassador_profile__assignments__status=AmbassadorAssignment.TaskStatus.ASSIGNED)
        )
    ).order_by('first_name')

    active_associate_assignments = AmbassadorAssignment.objects.filter(
        ambassador__isnull=False,
        status=AmbassadorAssignment.TaskStatus.ASSIGNED
    ).select_related('ambassador__user', 'client', 'project').order_by('-created_at')

    metrics = {
        'total_ambassadors': AmbassadorProfile.objects.filter(is_active_field_agent=True).count(),
        'total_consultants': ConsultantProfile.objects.filter(is_active_consultant=True).count(),
        'pending_verifications': (
            AmbassadorProfile.objects.filter(verification_status=AmbassadorProfile.VerificationStatus.PENDING).count() +
            ConsultantProfile.objects.filter(verification_status=ConsultantProfile.VerificationStatus.PENDING).count()
        ),
        'active_assignments': active_associate_assignments.count(),
        'pending_associate_requests_count': pending_associate_requests.count(),
    }

    context = {
        'metrics': metrics,
        'pending_associate_requests': pending_associate_requests,
        'available_associates': available_associates,
        'active_associate_assignments': active_associate_assignments,
    }
    return render(request, "dashboards/supervisor.html", context)


@login_required
@role_required([UserRole.SUPERVISOR, UserRole.ASSOCIATE_3, UserRole.ASSOCIATE_2])
def supervisor_associates(request):
    """Renders directory table managing associates with per-exam performance modal data."""
    
    # Fetch all active exams for reporting
    active_exams = Exam.objects.all()

    # Base query for Ambassadors
    ambassadors_users = User.objects.filter(role=UserRole.AMBASSADOR).select_related(
        'ambassador_profile'
    ).annotate(
        assignment_count=Count('ambassador_profile__assignments', distinct=True),
        total_exam_attempts=Count('exam_attempts', distinct=True),
        total_passed_exams=Count('exam_attempts__exam', filter=Q(exam_attempts__passed=True), distinct=True)
    ).prefetch_related('exam_attempts__exam').order_by('-id')

    # Build per-associate exam summaries for the modal popup
    for account in ambassadors_users:
        exam_summary = []
        user_attempts = account.exam_attempts.all()

        for exam in active_exams:
            attempts_for_exam = [a for a in user_attempts if a.exam_id == exam.id]
            # Order attempts descending by date
            attempts_for_exam.sort(key=lambda x: x.attempt_date, reverse=True)
            latest = attempts_for_exam[0] if attempts_for_exam else None

            exam_summary.append({
                'exam_id': exam.id,
                'exam_title': exam.title,
                'total_attempts': len(attempts_for_exam),
                'passed': latest.passed if latest else False,
                'latest_score': float(latest.score_percentage) if latest else None,
                'latest_date': latest.attempt_date.strftime('%b %d, %Y %H:%M') if latest else None,
                'status': 'PASSED' if (latest and latest.passed) else ('FAILED' if latest else 'UNATTEMPTED')
            })
        
        # Attach JSON-serialized summary to user object
        account.exam_summary_json = json.dumps(exam_summary)

    context = {
        'ambassadors': ambassadors_users,
        'total_active_exams': active_exams.count(),
    }

    return render(request, 'dashboards/supervisor_associates_list.html', context)



@login_required
@role_required([UserRole.SUPERVISOR, UserRole.ASSOCIATE_3, UserRole.ASSOCIATE_2])
def supervisor_process_verification(request, profile_id, action):
    """Processes verification assets against explicit design parameters."""
    if request.method == 'POST':
        target_user = get_object_or_404(User, id=profile_id)
        profile = get_object_or_404(AmbassadorProfile, user=target_user)
        
        # Enforce that documents exist before letting action execute
        if not profile.id_card or not profile.verification_selfie:
            messages.error(request, f"Cannot process verification: Associate {target_user.email} hasn't uploaded all files.")
            return redirect('dashboard:supervisor-associates')
            
        if action == 'verify':
            profile.verification_status = AmbassadorProfile.VerificationStatus.APPROVED
            profile.is_active_field_agent = True
            profile.save()
            messages.success(request, f"Successfully verified account and authorized Associate {target_user.email}.")
            
        elif action == 'decline':
            profile.verification_status = AmbassadorProfile.VerificationStatus.DECLINED
            profile.is_active_field_agent = False
            profile.save()
            messages.warning(request, f"Declined verification credentials for {target_user.email}.")
            
    return redirect('dashboard:supervisor-associates')



@login_required
@role_required([UserRole.SUPERVISOR, UserRole.ASSOCIATE_3, UserRole.ASSOCIATE_2])
def supervisor_client_payments(request):
    """
    Allows supervisors to view client transaction records and filter payments.
    """
    query = request.GET.get('q', '').strip()
    status_filter = request.GET.get('status', '').strip()

    payments = Payment.objects.select_related('user', 'package').all().order_by('-created_at')

    if query:
        payments = payments.filter(
            Q(ref__icontains=query) |
            Q(email__icontains=query) |
            Q(business_name__icontains=query) |
            Q(user__first_name__icontains=query) |
            Q(user__last_name__icontains=query)
        )

    if status_filter:
        if status_filter.lower() == 'success':
            payments = payments.filter(verified=True)
        elif status_filter.lower() == 'pending':
            payments = payments.filter(verified=False)

    all_payments = Payment.objects.all()
    total_revenue = all_payments.filter(verified=True).aggregate(total=Sum('amount'))['total'] or 0.00

    context = {
        'payments': payments,
        'query': query,
        'status_filter': status_filter,
        'total_revenue': total_revenue,
        'successful_count': all_payments.filter(verified=True).count(),
        'pending_count': all_payments.filter(verified=False).count(),
    }
    return render(request, 'dashboards/supervisor_client_payments.html', context)


@login_required
@role_required([UserRole.SUPERVISOR, UserRole.ASSOCIATE_3, UserRole.ASSOCIATE_2])
def supervisor_staff_schedules(request):
    """
    Displays weekly availability schedules for Consultants and Associates.
    """
    consult_available = Availability.objects.filter(
        user__role=UserRole.CONSULTANT
    ).select_related('user').order_by('weekday', 'start_time')

    associate_available = Availability.objects.filter(
        user__role=UserRole.AMBASSADOR
    ).select_related('user').order_by('weekday', 'start_time')

    consultants_availability = defaultdict(list)
    for slot in consult_available:
        consultants_availability[slot.user].append(slot)

    associates_availability = defaultdict(list)
    for slot in associate_available:
        associates_availability[slot.user].append(slot)

    context = {
        'consultants_availability': dict(consultants_availability),
        'associates_availability': dict(associates_availability),
    }
    return render(request, 'dashboards/supervisor_staff_schedules.html', context)


@login_required
@role_required([UserRole.SUPERVISOR, UserRole.ASSOCIATE_3, UserRole.ASSOCIATE_2])
def supervisor_verifications_list(request):
    """
    Lists pending, approved, and declined verifications for Associates and Consultants.
    """
    pending_associates = AmbassadorProfile.objects.select_related('user').order_by('-id')
    pending_consultants = ConsultantProfile.objects.select_related('user').order_by('-id')

    context = {
        'associates': pending_associates,
        'consultants': pending_consultants,
    }
    return render(request, 'dashboards/supervisor_verifications.html', context)


@login_required
@role_required([UserRole.SUPERVISOR, UserRole.ASSOCIATE_3, UserRole.ASSOCIATE_2])
def supervisor_process_ambassador_verification(request, profile_id, action):
    """
    Approves or declines verification assets submitted by an Associate.
    """
    if request.method == 'POST':
        target_user = get_object_or_404(User, id=profile_id)
        profile = get_object_or_404(AmbassadorProfile, user=target_user)

        if not profile.id_card or not profile.verification_selfie:
            messages.error(request, f"Cannot process verification: Associate {target_user.email} hasn't uploaded all files.")
            return redirect('dashboard:supervisor-verifications')

        if action == 'verify':
            profile.verification_status = AmbassadorProfile.VerificationStatus.APPROVED
            profile.is_active_field_agent = True
            profile.save()
            messages.success(request, f"Successfully verified Associate {target_user.email}.")
        elif action == 'decline':
            profile.verification_status = AmbassadorProfile.VerificationStatus.DECLINED
            profile.is_active_field_agent = False
            profile.save()
            messages.warning(request, f"Declined verification credentials for {target_user.email}.")

    return redirect('dashboard:supervisor-verifications')


@login_required
@role_required([UserRole.SUPERVISOR, UserRole.ASSOCIATE_3, UserRole.ASSOCIATE_2])
def supervisor_process_consultant_verification(request, profile_id, action):
    """
    Approves or declines verification assets submitted by a Consultant.
    """
    if request.method == 'POST':
        target_user = get_object_or_404(User, id=profile_id)
        profile = get_object_or_404(ConsultantProfile, user=target_user)

        if not profile.id_card or not profile.verification_selfie:
            messages.error(request, f"Cannot process verification: Consultant {target_user.email} hasn't uploaded all files.")
            return redirect('dashboard:supervisor-verifications')

        if action == 'verify':
            profile.verification_status = ConsultantProfile.VerificationStatus.APPROVED
            profile.is_active_consultant = True
            profile.save()
            messages.success(request, f"Successfully verified Consultant {target_user.email}.")
        elif action == 'decline':
            profile.verification_status = AmbassadorProfile.VerificationStatus.DECLINED
            profile.is_active_consultant = False
            profile.save()
            messages.warning(request, f"Declined verification credentials for {target_user.email}.")

    return redirect('dashboard:supervisor-verifications')



@login_required
@role_required([UserRole.SUPERVISOR, UserRole.ASSOCIATE_3, UserRole.ASSOCIATE_2])
def supervisor_reassign_associate(request, assignment_id):
    """
    Override and reassign an active or cancelled field associate assignment to another agent.
    """
    assignment = get_object_or_404(AmbassadorAssignment, pk=assignment_id)

    if request.method == "POST":
        new_associate_id = request.POST.get("associate_id")
        reason = request.POST.get("reassignment_reason", "").strip()

        if not new_associate_id:
            messages.error(request, "Please select a valid associate to complete the reassignment.")
            return redirect("dashboard:supervisor-dashboard")

        ambassador_profile = get_object_or_404(AmbassadorProfile, user_id=new_associate_id)
        previous_agent = assignment.ambassador.user.get_full_name() if assignment.ambassador else "Unassigned"

        assignment.ambassador = ambassador_profile
        assignment.status = AmbassadorAssignment.TaskStatus.ASSIGNED
        assignment.cancellation_reason = None
        assignment.save(update_fields=['ambassador', 'status', 'cancellation_reason'])

        create_activity_log(
            user=request.user,
            category=LogCategory.SYSTEM,
            description=f"Supervisor reassigned client task #{assignment.id} from {previous_agent} to {ambassador_profile.user.get_full_name()}. Reason: {reason or 'N/A'}"
        )

        messages.success(request, f"Successfully reassigned task to {ambassador_profile.user.get_full_name()}.")

    return redirect("dashboard:supervisor-dashboard")


@login_required
@role_required([UserRole.SUPERVISOR, UserRole.ASSOCIATE_3, UserRole.ASSOCIATE_2])
def supervisor_project_oversight(request):
    """
    Read-only global operational overview monitoring all active client project boards
    and flagging delayed or paused activities.
    """
    today = timezone.now().date()
    
    projects = ClientProject.objects.select_related(
        'client', 'assigned_consultant'
    ).prefetch_related('activities').order_by('-updated_at')

    # Flag projects containing delayed or paused tasks
    flagged_projects = []
    for project in projects:
        delayed_tasks = project.activities.filter(
            Q(activity_status=ActivityStatus.PAUSED) | 
            Q(activity_deadline__lt=today, activity_status__in=[ActivityStatus.ONGOING, ActivityStatus.NOT_STARTED])
        )
        if delayed_tasks.exists():
            flagged_projects.append({
                'project': project,
                'delayed_count': delayed_tasks.count(),
                'delayed_tasks': delayed_tasks
            })

    context = {
        'projects': projects,
        'flagged_projects': flagged_projects,
        'total_projects_count': projects.count(),
    }
    return render(request, "dashboards/supervisor_project_oversight.html", context)


@login_required
@role_required([UserRole.SUPERVISOR, UserRole.ASSOCIATE_3, UserRole.ASSOCIATE_2])
def supervisor_payout_audit_queue(request):
    """
    Review and audit field assignment completion sign-offs before marking payouts 
    ready for Superadmin financial settlement.
    """
    if request.method == "POST":
        assignment_id = request.POST.get("assignment_id")
        action = request.POST.get("action")
        assignment = get_object_or_404(AmbassadorAssignment, pk=assignment_id)

        if action == "approve_payout":
            assignment.status = AmbassadorAssignment.TaskStatus.COMPLETED
            assignment.payout_processed = True
            assignment.save(update_fields=['status', 'payout_processed'])
            
            create_activity_log(
                user=request.user,
                category=LogCategory.SYSTEM,
                description=f"Supervisor approved payout clearance for assignment #{assignment.id} (Associate: {assignment.ambassador.user.email})."
            )
            messages.success(request, f"Payout for assignment #{assignment.id} approved for settlement.")
            
        elif action == "reject_payout":
            note = request.POST.get("audit_note", "").strip()
            assignment.ambassador_marked_complete = False
            assignment.save(update_fields=['ambassador_marked_complete'])
            
            create_activity_log(
                user=request.user,
                category=LogCategory.SYSTEM,
                description=f"Supervisor flagged assignment #{assignment.id} payout submission. Note: {note}"
            )
            messages.warning(request, f"Reopened assignment #{assignment.id} for associate revision.")

        return redirect("dashboard:supervisor-payout-audit")

    # Fetch completed sign-offs awaiting supervisor payout audit
    pending_payouts = AmbassadorAssignment.objects.filter(
        ambassador_marked_complete=True,
        payout_processed=False
    ).select_related('ambassador__user', 'client', 'project').order_by('-updated_at')

    context = {
        'pending_payouts': pending_payouts,
        'pending_payouts_count': pending_payouts.count(),
    }
    return render(request, "dashboards/supervisor_payout_audit.html", context)


@login_required
@role_required([UserRole.SUPERVISOR, UserRole.ASSOCIATE_3, UserRole.ASSOCIATE_2])
def supervisor_staff_activity_logs(request):
    """
    Filtered activity log audit view displaying actions performed by Consultants and Associates.
    """
    category_filter = request.GET.get('category', '').strip()
    query = request.GET.get('q', '').strip()

    staff_roles = [UserRole.CONSULTANT, UserRole.AMBASSADOR]
    logs = ActivityLog.objects.filter(
        user__role__in=staff_roles
    ).select_related('user').order_by('-timestamp')

    if category_filter:
        logs = logs.filter(category=category_filter)

    if query:
        logs = logs.filter(
            Q(description__icontains=query) |
            Q(user__first_name__icontains=query) |
            Q(user__last_name__icontains=query) |
            Q(user__email__icontains=query)
        )

    paginator = Paginator(logs, 20)
    page = request.GET.get('page', 1)
    
    try:
        paginated_logs = paginator.page(page)
    except PageNotAnInteger:
        paginated_logs = paginator.page(1)
    except EmptyPage:
        paginated_logs = paginator.page(paginator.num_pages)

    context = {
        'logs': paginated_logs,
        'query': query,
        'category_filter': category_filter,
        'categories': LogCategory.choices,
    }
    return render(request, "dashboards/supervisor_activity_logs.html", context)


@login_required
@role_required([UserRole.SUPERVISOR, UserRole.ASSOCIATE_3, UserRole.ASSOCIATE_2])
def supervisor_create_client_view(request):
    """Allows Supervisor to manually onboard a client and generate verified payment records."""
    
    if request.method == "POST":
        form = AdminClientCreationForm(request.POST)
        if form.is_valid():
            with transaction.atomic():
                # Save User Account
                user = form.save()
                raw_password = form.raw_password
                
                package_type = form.cleaned_data.get('package_type')
                custom_amount = form.cleaned_data.get('custom_amount')
                
                # PERPETUAL FIX: Reuse standard packages; only create new records for custom overrides
                if custom_amount or package_type == PackageType.CUSTOM:
                    package = AssessmentPackage.objects.create(
                        package_type=package_type,
                        custom_price=custom_amount if custom_amount else None
                    )
                else:
                    package, _ = AssessmentPackage.objects.get_or_create(
                        package_type=package_type,
                        custom_price__isnull=True,
                        custom_title__isnull=True
                    )

                # Create Verified Payment Record
                payment = Payment.objects.create(
                    user=user,
                    package=package,
                    business_name=user.business_name or f"{user.get_full_name()}'s Business",
                    amount=package.price,
                    email=user.email,
                    verified=True
                )

            # Store credentials in session for single-view retrieval
            request.session['created_client_info'] = {
                'email': user.email,
                'password': raw_password,
                'full_name': user.get_full_name(),
                'business_name': user.business_name,
                'package_title': package.title,
                'amount_paid': f"GHS {payment.amount}",
                'payment_ref': payment.ref
            }

            messages.success(request, f"Client account created successfully for {user.get_full_name()}!")
            return redirect("dashboard:supervisor-client-created-success")
    else:
        form = AdminClientCreationForm()

    context = {
        "form": form,
        "title": "Add New Client"
    }
    return render(request, "dashboards/supervisor_create_client.html", context)



@login_required
@role_required([UserRole.SUPERVISOR, UserRole.ASSOCIATE_3, UserRole.ASSOCIATE_2])
def supervisor_add_historical_payment_view(request, user_id):
    """Log past/historical payments for an existing user account."""
    target_user = get_object_or_404(User, id=user_id)
    
    if request.method == "POST":
        form = HistoricalPaymentRequestForm(request.POST)
        if form.is_valid():
            payment_req = form.save(user=target_user, created_by=request.user)
            messages.success(
                request, 
                f"Historical payment of GHS {payment_req.amount} logged for {target_user.get_full_name()}."
            )
            return redirect("dashboard:supervisor-user-detail", pk=target_user.pk)
    else:
        form = HistoricalPaymentRequestForm()

    context = {
        "form": form,
        "target_user": target_user,
        "title": f"Log Historical Payment - {target_user.get_full_name()}"
    }
    return render(request, "dashboards/supervisor_add_historical_payment.html", context)


@login_required
@role_required([UserRole.SUPERVISOR, UserRole.ASSOCIATE_3, UserRole.ASSOCIATE_2])
def supervisor_client_created_success_view(request):
    """Displays temporary account credentials immediately after manual client creation."""
    client_info = request.session.pop('created_client_info', None)
    
    if not client_info:
        return redirect("dashboard:supervisor-create-client")

    context = {
        "client_info": client_info,
    }
        
    return render(request, "dashboards/supervisor_client_success.html", context)



@login_required
@role_required([UserRole.SUPERVISOR, UserRole.ASSOCIATE_3, UserRole.ASSOCIATE_2])
def supervisor_user_list(request):
    """Lists all clients with search by name/email/phone and filter by role."""
    query = request.GET.get('q', '').strip()
    role_filter = request.GET.get('role', '').strip()

    users = User.objects.filter(role=UserRole.USER).order_by('-id')

    if query:
        users = users.filter(
            Q(email__icontains=query) |
            Q(first_name__icontains=query) |
            Q(last_name__icontains=query) |
            Q(whatsapp_number__icontains=query)
        )

    if role_filter:
        users = users.filter(role=role_filter)

    context = {
        'users': users,
        'query': query,
        'role_filter': role_filter,
    }
    return render(request, 'dashboards/supervisor_user_list.html', context)


@login_required
@role_required([UserRole.SUPERVISOR, UserRole.ASSOCIATE_3, UserRole.ASSOCIATE_2])
def supervisor_user_detail(request, pk):
    """Shows full account profile including attached profiles, exam history, and payment history."""
    target_user = get_object_or_404(User, pk=pk)
    
    # Fetch Exam History
    exam_attempts = ExamAttempt.objects.filter(user=target_user).order_by('-attempt_date')
    latest_exam_attempt = exam_attempts.first()
    has_passed_exam = exam_attempts.filter(passed=True).exists()
    
    # Check related manager dynamically and optimize related package lookups
    payments_manager = getattr(target_user, 'payments', None) or getattr(target_user, 'payment_set', None)
    onboarding_payments = payments_manager.select_related('package').all() if payments_manager else []
    
    custom_payments = PaymentRequest.objects.filter(user=target_user).order_by('-created_at')
    
    context = {
        'target_user': target_user,
        'ambassador_profile': getattr(target_user, 'ambassador_profile', None),
        'consultant_profile': getattr(target_user, 'consultantprofile', None),
        'onboarding_payments': onboarding_payments,
        'custom_payments': custom_payments,
        # Exam Analytics
        'exam_attempts': exam_attempts,
        'latest_exam_attempt': latest_exam_attempt,
        'has_passed_exam': has_passed_exam,
    }
    return render(request, 'dashboards/supervisor_user_detail.html', context)


@login_required
@role_required([UserRole.SUPERVISOR, UserRole.ASSOCIATE_3, UserRole.ASSOCIATE_2])
def supervisor_user_update(request, pk):
    """
    Handles updating base User details for regular users.
    """
    target_user = get_object_or_404(User, pk=pk)
    
    user_form = AdminUserManagementForm(
        request.POST or None, 
        request.FILES or None, 
        instance=target_user
    )

    if request.method == 'POST':
        if user_form.is_valid():
            user_form.save()
            messages.success(request, f"Account details for {target_user.email} updated successfully.")
            return redirect('dashboard:supervisor-user-detail', pk=target_user.pk)

    context = {
        'target_user': target_user,
        'user_form': user_form,
    }
    return render(request, 'dashboards/supervisor_user_edit.html', context)



@login_required
@role_required([UserRole.SUPERVISOR, UserRole.ASSOCIATE_3, UserRole.ASSOCIATE_2])
@require_POST
def supervisor_user_toggle_active(request, pk):
    """Safely toggles active status to enable/disable user accounts without deleting records."""
    target_user = get_object_or_404(User, pk=pk)
    
    if target_user == request.user:
        messages.error(request, "You cannot deactivate your own administrative account.")
        return redirect('dashboard:supervisor-user-list')

    target_user.is_active = not target_user.is_active
    target_user.save()

    action = "activated" if target_user.is_active else "deactivated"
    messages.info(request, f"Account for {target_user.email} has been {action}.")
    return redirect('dashboard:supervisor-user-list')




# ****************************************************** CONSULTANT DASHBOARD ************************************************** #
# ****************************************************************************************************************************** #

@login_required
@role_required([UserRole.CONSULTANT])
def consultant_dashboard(request):
    """
    High-level operational overview desk for PFS consultants.
    Computes accurate performance metrics dynamically and isolates document action
    queues ONLY for clients assigned to the logged-in consultant.
    """
    User = get_user_model()
    consultant = request.user

    # Optimize Client Project Footprint using ORM Annotations
    annotated_projects = ClientProject.objects.filter(
        assigned_consultant=consultant
    ).annotate(
        total_activities=Count('activities'),
        completed_activities=Count('activities', filter=Q(activities__activity_status=ActivityStatus.COMPLETED))
    )

    # Derive Progress Metrics on ClientProject
    completed_projects_qs = annotated_projects.filter(
        total_activities__gt=0, 
        total_activities=F('completed_activities')
    )
    completed_vaults_count = completed_projects_qs.count()

    active_projects_qs = annotated_projects.exclude(
        total_activities__gt=0, 
        total_activities=F('completed_activities')
    )
    total_active_projects_count = active_projects_qs.count()

    active_onboarding_count = active_projects_qs.filter(completed_activities=0).count()

    # Step Phase Routing Counts
    facility_phase_count = active_projects_qs.filter(
        activities__activity_name__icontains="Facility",
        activities__activity_status__in=[ActivityStatus.ONGOING, ActivityStatus.NOT_STARTED, ActivityStatus.CLIENT_TASK]
    ).distinct().count()

    label_phase_count = active_projects_qs.filter(
        activities__activity_name__icontains="Label",
        activities__activity_status__in=[ActivityStatus.ONGOING, ActivityStatus.NOT_STARTED, ActivityStatus.CLIENT_TASK]
    ).distinct().count()

    # Strictly scoped Pending Documents Query for the assigned consultant
    pending_assigned_documents = ClientDocument.objects.filter(
        client__projects__assigned_consultant=consultant,
        status=DocumentStatus.PENDING
    ).distinct()

    # Assembled Context Architecture
    context = {
        "metrics": {
            "total_clients": User.objects.filter(
                role="USER", 
                projects__assigned_consultant=consultant
            ).distinct().count(),
            "total_active_projects": total_active_projects_count,
            "active_onboarding": active_onboarding_count,
            "urgent_attention": pending_assigned_documents.count(),
            "completed_vaults": completed_vaults_count,
            "facility_phase_count": facility_phase_count,
            "label_phase_count": label_phase_count,
        },
        "recent_pending_uploads": (
            pending_assigned_documents.select_related('client')
            .order_by("-updated_at")[:5]
        )
    }

    return render(request, "dashboards/consultant.html", context)



@login_required
@role_required([UserRole.CONSULTANT])
def consultant_availability(request):
    current_monday = get_monday()
        
    # Get week selection from GET params (0 = Current Week, 1 = Next Week)
    week_offset = int(request.GET.get("week", 0))
    selected_monday = current_monday + timedelta(weeks=week_offset)
    selected_sunday = selected_monday + timedelta(days=6)

    if request.method == "POST":
        form = AvailabilityForm(request.POST)
        if form.is_valid():
            availability = form.save(commit=False)
            availability.user = request.user
            availability.week_start_date = selected_monday
            availability.save()

            messages.success(request, f"Availability added for week of {selected_monday.strftime('%b %d')}.")
            return redirect(f"{request.path}?week={week_offset}")
    else:
        form = AvailabilityForm()

    # Query entries specifically for the active week
    active_availabilities = Availability.objects.filter(
        user=request.user,
        week_start_date=selected_monday
    ).order_by("start_time")

    # Group availabilities by day
    grouped = {}
    for day, label in Availability.WeekDay.choices:
        grouped[label] = active_availabilities.filter(weekday=day)

    # Find when this specific week's schedule was set/updated
    last_updated = active_availabilities.order_by("-updated_at").first()

    context = {
        "form": form,
        "grouped": grouped,
        "selected_monday": selected_monday,
        "selected_sunday": selected_sunday,
        "week_offset": week_offset,
        "last_updated": last_updated.updated_at if last_updated else None,
    }
    return render(request, "dashboards/consultant_availability.html", context)


@login_required
@role_required([UserRole.CONSULTANT])
@require_POST
def edit_availability(request, pk):
    availability = get_object_or_404(Availability, pk=pk, user=request.user)

    form = AvailabilityForm(request.POST, instance=availability)
    if form.is_valid():
        form.save()
        messages.success(request, "Availability updated.")
    else:
        for field, errors in form.errors.items():
            for error in errors:
                messages.error(request, f"Update failed: {error}")

    return redirect("dashboard:consultant-availability")


@login_required
@role_required([UserRole.CONSULTANT])
@require_POST
def delete_availability(request, pk):
    availability = get_object_or_404(Availability, pk=pk, user=request.user)

    availability.delete()
    messages.success(request, "Availability removed.")

    return redirect("dashboard:consultant-availability")


@login_required
@role_required([UserRole.CONSULTANT])
def consultant_client_submissions(request):
    """
    Master queue view for PFS consultants.
    Fetches all accounts matching UserRole.USER with database-level pagination.
    """
    clients_queryset = (
        User.objects.filter(role=UserRole.USER)
        .prefetch_related('documents')
        .order_by('-id')
    )

    # Server-Side Pagination Extraction
    page = request.GET.get('page', 1)
    paginator = Paginator(clients_queryset, 10)

    try:
        paginated_clients = paginator.page(page)
    except PageNotAnInteger:
        paginated_clients = paginator.page(1)
    except EmptyPage:
        paginated_clients = paginator.page(paginator.num_pages)

    # Compile the operational dashboard data matrix
    clients_data = []
    for client in paginated_clients:
        # Dynamically fetch required types & count per individual client
        required_types = get_required_document_types(client)
        required_count = len(required_types)

        uploaded_count = client.documents.filter(
            document_type__in=required_types
        ).exclude(file="").count()
        
        percentage = int((uploaded_count / required_count) * 100) if required_count > 0 else 0
        is_complete = uploaded_count >= required_count

        clients_data.append({
            'client': client,
            'uploaded_count': uploaded_count,
            'required_count': required_count,
            'percentage': percentage,
            'is_complete': is_complete
        })

    context = {
        'clients_data': clients_data,
        'page_obj': paginated_clients,
    }
    return render(request, "dashboards/consultant_client_submissions.html", context)


@login_required
@role_required([UserRole.CONSULTANT])
def review_client_portfolio(request, client_id):
    """
    Renders an exclusive review audit workspace tracking single client assets
    coupled with contextual sequential pagination indexing fields.
    """

    client = get_object_or_404(User, id=client_id, role=UserRole.USER)
    client_docs = client.documents.all()

    active_projects = client.projects.all().order_by("-id")
    
    # Map existing uploaded documents for lookup
    uploaded_dict = {
        doc.document_type: doc for doc in client_docs 
        if doc.document_type != DocumentType.SUPPLEMENTARY
    }
    
    # Dynamically resolve mandatory document keys for this specific client
    required_keys = get_required_document_types(client)
    doc_choices_dict = dict(DocumentType.choices)

    documents_data = []
    for type_key in required_keys:
        documents_data.append({
            'type_key': type_key,
            'type_label': doc_choices_dict.get(type_key, type_key),
            'doc': uploaded_dict.get(type_key, None)
        })

    # Fetch supplementary documents separately
    supplementary_documents = client_docs.filter(document_type=DocumentType.SUPPLEMENTARY).order_by('id')

    context = {
        'client': client,
        'documents_data': documents_data,
        'supplementary_documents': supplementary_documents,
        'active_projects': active_projects,
    }
    return render(request, "dashboards/audit_client.html", context)


@login_required
@role_required([UserRole.CONSULTANT])
def process_audit_action(request, doc_id):
    """
    POST route handling immediate validation switches targeting a ClientDocument row.
    """
    if request.method == 'POST':
        document = get_object_or_404(ClientDocument, id=doc_id)
        action_type = request.POST.get('action_type')

        display_name = document.custom_title if document.document_type == DocumentType.SUPPLEMENTARY else document.get_document_type_display()

        if document.status == DocumentStatus.APPROVED:
            messages.error(request, "This action cannot be performed. This document has already been verified and locked.")
            return redirect('dashboard:review-client', client_id=document.client.id)

        if action_type == 'APPROVE':
            document.status = DocumentStatus.APPROVED
            document.rejection_reason = ""
            document.save()
            
            ActivityLog.objects.create(
                user=document.client,
                category=LogCategory.SYSTEM,
                description=f"Document '{display_name}' was verified and approved."
            )
            messages.success(request, f"Approved document: '{display_name}'.")

        elif action_type == 'REJECT':
            reason = request.POST.get('rejection_reason', '').strip()
            
            if not reason:
                messages.error(request, f"You must provide a rejection reason to flag '{display_name}' as rejected.")
                return redirect('dashboard:review-client', client_id=document.client.id)
                
            document.status = DocumentStatus.REJECTED
            document.rejection_reason = reason
            document.save()
            
            ActivityLog.objects.create(
                user=document.client,
                category=LogCategory.SYSTEM,
                description=f"Error flagged on '{display_name}'. Revision requested."
            )
            messages.warning(request, f"Uploaded document for '{display_name}' needs to be revised.")

        return redirect('dashboard:review-client', client_id=document.client.id)
        
    return redirect('dashboard:consultant-dashboard')


@login_required
@role_required([UserRole.CONSULTANT])
def consultant_companies_list(request):
    """
    Master searchable directory of registered client companies assigned to the logged-in consultant.
    Dynamically computes completion rates based on sector-specific mandatory documents.
    """
    
    consultant = request.user
    search_query = request.GET.get('search', '').strip()

    # Filter clients strictly assigned to this consultant via active projects
    clients_qs = User.objects.filter(
        role=UserRole.USER,
        projects__assigned_consultant=consultant
    ).distinct()

    # Apply search parameters if present
    if search_query:
        clients_qs = clients_qs.filter(
            Q(business_name__icontains=search_query) | 
            Q(first_name__icontains=search_query) | 
            Q(last_name__icontains=search_query) | 
            Q(email__icontains=search_query)
        )

    # Annotate high-level document stats and prefetch related documents to prevent N+1 queries
    clients_qs = clients_qs.annotate(
        total_docs=Count('documents'),
        latest_upload=Max('documents__updated_at')
    ).prefetch_related('documents').order_by('business_name', '-id')

    companies_data = []

    # Evaluate dynamic sector-specific document requirements per client
    for client in clients_qs:
        required_types = get_required_document_types(client)
        required_count = len(required_types)

        # Evaluate in-memory using prefetched related objects
        client_docs = client.documents.all()

        # Client Projects
        assigned_projects = client.projects.all()

        approved_core = sum(
            1 for doc in client_docs 
            if doc.document_type in required_types and doc.status == DocumentStatus.APPROVED
        )

        submitted_core = sum(
            1 for doc in client_docs 
            if doc.document_type in required_types and doc.file
        )

        has_pending = any(doc.status == DocumentStatus.PENDING for doc in client_docs)
        
        completion_rate = int((approved_core / required_count) * 100) if required_count > 0 else 0

        companies_data.append({
            'client': client,
            'completion_rate': completion_rate,
            'approved_count': approved_core,
            'required_count': required_count,
            'submitted_count': submitted_core,
            'has_pending': has_pending,
            'latest_upload': client.latest_upload,
            'assigned_projects': assigned_projects,
        })

    context = {
        'companies_data': companies_data,
        'search_query': search_query,
    }

    return render(request, "dashboards/consultant_companies_list.html", context)


@login_required
@role_required([UserRole.CONSULTANT])
def consultant_company_overview(request, client_id):
    """
    360 degree snapshot profile for a specific client company.
    """
    client = get_object_or_404(User, id=client_id, role=UserRole.USER)
    
    docs = client.documents.all()
    approved_count = docs.filter(status=DocumentStatus.APPROVED).count()
    pending_count = docs.filter(status=DocumentStatus.PENDING).count()
    rejected_count = docs.filter(status=DocumentStatus.REJECTED).count()
    
    recent_logs = ActivityLog.objects.filter(user=client).order_by('-timestamp')[:6]
    
    if rejected_count > 0:
        account_status = "Action Required"
        status_color = "amber"
    elif pending_count > 0:
        account_status = "Under Review"
        status_color = "indigo"
    elif approved_count >= 3:
        account_status = "Fully Compliant"
        status_color = "emerald"
    else:
        account_status = "Incomplete Setup"
        status_color = "slate"

    context = {
        'client': client,
        'stats': {
            'approved': approved_count,
            'pending': pending_count,
            'rejected': rejected_count,
            'total': docs.count()
        },
        'account_status': account_status,
        'status_color': status_color,
        'recent_logs': recent_logs,
    }
    return render(request, "dashboards/consultant_company_overview.html", context)


@login_required
@role_required([UserRole.CONSULTANT])
def initiate_client_project(request, client_id):
    """
    Audits and validates target account mandatory asset statuses, establishes the master 
    workspace model instance, and delegates task creation safely to the database layer.
    """
    client_user = get_object_or_404(User, id=client_id, role=UserRole.USER)

    # Confirm mandatory onboarding compliance assets are approved
    required_types = get_required_document_types(client_user)
    approved_core_count = client_user.documents.filter(
        document_type__in=required_types,
        status=DocumentStatus.APPROVED
    ).count()
    
    if approved_core_count < len(required_types):
        messages.error(
            request, 
            f"Cannot initialize project. This client has only completed {approved_core_count}/{len(required_types)} mandatory document approvals."
        )
        return redirect("dashboard:review-client", client_id=client_user.id)
    
    # Prevent duplicate active projects on a single user profile
    if hasattr(client_user, 'project_file'):
        messages.warning(request, "An active project already exists for this client.")
        return redirect("dashboard:project-board", project_id=client_user.project_file.id)

    # FORM OPERATIONS HANDLER
    if request.method == "POST":
        group = request.POST.get("group")
        client_package = request.POST.get("client_package")
        category = request.POST.get("category")
        region = request.POST.get("region")
        project_start_date = request.POST.get("project_start_date")
        product_names = request.POST.get("product_names", "")
        overall_project_notes = request.POST.get("overall_project_notes", "")
        
        try:
            with transaction.atomic():
                # Writing the project to the database triggers the post_save receiver cleanly
                project = ClientProject.objects.create(
                    client=client_user,
                    group=group,
                    client_package=client_package,
                    category=category,
                    region=region,
                    project_start_date=project_start_date,
                    product_names=product_names,
                    overall_project_notes=overall_project_notes,
                    assigned_consultant=request.user
                )

            messages.success(request, f"Project board activated successfully for {client_user.business_name or client_user.email}!")
            return redirect("dashboard:project-board", project_id=project.id)

        except Exception as e:
            messages.error(request, f"Project initiation failure: {str(e)}")
            return redirect("dashboard:initiate-client-project", client_id=client_user.id)

    # DATA PRESENTATION PROCESSING
    frontend_blueprints = {
        choice_key: get_activities_for_package(choice_key)
        for choice_key, _ in PackageChoices.choices
    }

    context = {
        "target_client": client_user,
        "groups": ProjectGroup.choices,
        "packages": PackageChoices.choices,
        "categories": ProductCategory.choices,
        "regions": ClientRegion.choices,
        "blueprints_json": json.dumps(frontend_blueprints),
    }
    return render(request, "dashboards/initiate_project.html", context)


@login_required
@role_required([UserRole.CONSULTANT])
def project_service_board(request, project_id):
    """
    Renders the dedicated consultant workflow control engine for a single client project file.
    """
    project = get_object_or_404(
        ClientProject.objects.select_related('client', 'assigned_consultant').prefetch_related('activities'),
        id=project_id
    )

    if request.method == "POST":
        action = request.POST.get('action')

        # Add new subitem
        if action == "add_subitem":
            name = request.POST.get('activity_name')
            if name:
                ProjectActivity.objects.create(
                    project=project,
                    activity_name=name
                )
        
        # Add a note
        elif action == "add_note":
            activity_id = request.POST.get('activity_id')
            text = request.POST.get('note_text')
            if activity_id and text:
                activity = ProjectActivity.objects.get(id=activity_id, project=project)
                ActivityNote.objects.create(activity=activity, note_text=text)

        # Update Payment Status
        elif action == "update_payment":
            activity_id = request.POST.get('activity_id')
            val = request.POST.get('status_value')
            if activity_id and val:
                act = ProjectActivity.objects.get(id=activity_id, project=project)
                act.payment_status = val
                act.save()

        # Update Activity Status
        elif action == "update_activity_status":
            activity_id = request.POST.get('activity_id')
            val = request.POST.get('status_value')
            if activity_id and val:
                act = ProjectActivity.objects.get(id=activity_id, project=project)
                act.activity_status = val
                act.save()

        return redirect('dashboard:project-board', project_id=project.id)
    
    context = {
        'project': project,
        'payment_choices': PaymentStatus.choices,
        'activity_choices': ActivityStatus.choices,
    }
    
    return render(request, 'dashboards/project_board.html', context)


@login_required
@role_required([UserRole.CONSULTANT])
def update_activity_status(request, activity_id):
    """
    Processes seamless inline dropdown choices straight from the board grid.
    """
    if request.method == "POST":
        activity = get_object_or_404(ProjectActivity, id=activity_id)
        update_type = request.POST.get("update_type")
        status_value = request.POST.get("status_value")
        
        if update_type == "PAYMENT":
            activity.payment_status = status_value
        elif update_type == "ACTIVITY":
            activity.activity_status = status_value
            
        activity.save()
        return redirect("dashboard:project-board", project_id=activity.project.id)
        
    return redirect("dashboard:consultant-dashboard")


@login_required
@role_required([UserRole.CONSULTANT])
def consultant_profile(request):
    """Displays and processes updates to contact info and verification uploads for Consultants."""
    profile, _ = ConsultantProfile.objects.get_or_create(user=request.user)

    if request.method == 'POST':
        user_form = BaseUserProfileForm(request.POST, instance=request.user)
        profile_form = ConsultantVerificationForm(request.POST, request.FILES, instance=profile)

        if user_form.is_valid() and profile_form.is_valid():
            with transaction.atomic():
                user_form.save()

                profile_obj = profile_form.save(commit=False)
                
                # Reset verification status back to PENDING if CV, ID, or selfie is replaced
                if any(k in request.FILES for k in ['cv', 'id_card', 'verification_selfie']):
                    profile_obj.verification_status = ConsultantProfile.VerificationStatus.PENDING
                    profile_obj.is_active_field_agent = False

                profile_obj.save()

            create_activity_log(
                user=request.user,
                category=LogCategory.PROFILE,
                description="Updated consultant profile and verification documents."
            )
            messages.success(request, "Your profile details and credentials have been updated successfully.")
            return redirect('dashboard:consultant-profile')
    else:
        user_form = BaseUserProfileForm(instance=request.user)
        profile_form = ConsultantVerificationForm(instance=profile)

    context = {
        'user_form': user_form,
        'profile_form': profile_form,
        'profile': profile,
    }
    return render(request, 'dashboards/consultant_profile.html', context)


# GLOBAL PROJECTS BOARD
@login_required
@role_required([UserRole.CONSULTANT])
def global_operations_boards(request):
    """
    Renders a top-level macro overview of the operational ecosystem.
    Gathers all active initialized client projects and buckets them tightly 
    by their overarching ProjectGroup category boards.
    """
    # Grab all active projects with prefetched records for dynamic performance tracking
    projects = ClientProject.objects.select_related('client', 'assigned_consultant').prefetch_related('activities').all()
    
    # Initialize an empty matrix mapped directly to your model's ProjectGroup choices
    boards_matrix = {
        group_key: {
            "label": group_label,
            "projects": [],
            "total_subitems_count": 0
        }
        for group_key, group_label in ProjectGroup.choices
    }
    
    # Map, bucket, and tally subactivities across categories cleanly
    for proj in projects:
        group_key = proj.group
        if group_key in boards_matrix:
            subitems_count = proj.activities.count()
            boards_matrix[group_key]["projects"].append(proj)
            boards_matrix[group_key]["total_subitems_count"] += subitems_count

    context = {
        "boards_matrix": boards_matrix,
    }
    return render(request, "dashboards/global_boards.html", context)




#********************************************************** ASSOCIATE DASHBOARD **************************************************#
#******************************************************************************************************************************#
# ASSOCIATE Dashboard Overview
@login_required
@role_required([UserRole.AMBASSADOR])
def ambassador_dashboard(request):
    """
    Renders the operational hub for PFS Associates.
    Swaps presentation layers dynamically based on backend verification flags.
    """
    try:
        profile = request.user.ambassador_profile
        is_verified = profile.is_active_field_agent
    except AmbassadorProfile.DoesNotExist:
        profile = None
        is_verified = False

    active_assignments = []
    available_clients = []
    completed_payouts_total = "0.00"

    if is_verified:
        # Fetch client tracks currently managed by this ambassador agent
        raw_assignments = AmbassadorAssignment.objects.filter(
            ambassador=profile, 
            status='ASSIGNED'
        ).select_related('client').prefetch_related('client__documents')

        # Calculate settled payouts ledger summary metrics
        payout_count = AmbassadorAssignment.objects.filter(
            ambassador=profile,
            status='COMPLETED',
            payout_processed=True
        ).count()
        completed_payouts_total = f"{payout_count * 150.00:.2f}"

        # Enrich active assignments with document progress metadata
        for assignment in raw_assignments:
            client = assignment.client
            client_required_types = get_required_document_types(client)
            
            # Exclude rejected documents from valid count
            valid_docs = client.documents.exclude(status=DocumentStatus.REJECTED)
            uploaded_types = set(valid_docs.values_list('document_type', flat=True))

            missing_docs = []
            for doc_type in client_required_types:
                if doc_type not in uploaded_types:
                    try:
                        label = DocumentType(doc_type).label
                    except ValueError:
                        label = doc_type
                    missing_docs.append({'code': doc_type, 'label': label})

            total_required = len(client_required_types)
            matching_uploaded = [dt for dt in client_required_types if dt in uploaded_types]
            total_uploaded = len(matching_uploaded)

            active_assignments.append({
                'id': assignment.id,
                'client': client,
                'modality': getattr(assignment, 'modality', None),
                'get_modality_display': assignment.get_modality_display() if hasattr(assignment, 'get_modality_display') else '',
                'ambassador_marked_complete': getattr(assignment, 'ambassador_marked_complete', False),
                'client_marked_complete': getattr(assignment, 'client_marked_complete', False),
                'total_uploaded': total_uploaded,
                'total_required': total_required,
                'missing_types': missing_docs,
            })

        # Gather all client IDs currently claimed by an active ambassador
        claimed_client_ids = AmbassadorAssignment.objects.filter(
            status='ASSIGNED'
        ).values_list('client_id', flat=True)

        # Prefetch ONLY documents to eliminate N+1 queries
        open_clients = User.objects.filter(
            role=UserRole.USER
        ).exclude(
            id__in=claimed_client_ids
        ).prefetch_related(
            'documents'
        ).order_by('-id')

        for client in open_clients:
            client_required_types = get_required_document_types(client)
            
            valid_docs = client.documents.exclude(status=DocumentStatus.REJECTED)
            uploaded_types = set(valid_docs.values_list('document_type', flat=True))

            missing_docs = []
            for doc_type in client_required_types:
                if doc_type not in uploaded_types:
                    try:
                        label = DocumentType(doc_type).label
                    except ValueError:
                        label = doc_type
                    missing_docs.append({'code': doc_type, 'label': label})

            total_required = len(client_required_types)
            matching_uploaded = [doc_type for doc_type in client_required_types if doc_type in uploaded_types]
            total_uploaded = len(matching_uploaded)

            if total_uploaded < total_required or total_required == 0:
                available_clients.append({
                    'client': client,
                    'total_uploaded': total_uploaded,
                    'total_required': total_required,
                    'required_types': client_required_types,
                    'uploaded_types': uploaded_types,
                    'missing_types': missing_docs,
                })

    context = {
        'profile': profile,
        'is_verified': is_verified,
        'active_assignments': active_assignments,
        'available_clients': available_clients,
        'completed_payouts_total': completed_payouts_total,
    }
    return render(request, 'dashboards/ambassador.html', context)



@login_required
@role_required([UserRole.AMBASSADOR])
def associate_availability(request):
    current_monday = get_monday()
    
    # Get week selection from GET params (0 = Current Week, 1 = Next Week)
    week_offset = int(request.GET.get("week", 0))
    selected_monday = current_monday + timedelta(weeks=week_offset)
    selected_sunday = selected_monday + timedelta(days=6)

    if request.method == "POST":
        form = AvailabilityForm(request.POST)
        if form.is_valid():
            availability = form.save(commit=False)
            availability.user = request.user
            availability.week_start_date = selected_monday
            availability.save()

            messages.success(request, f"Availability added for week of {selected_monday.strftime('%b %d')}.")
            return redirect(f"{request.path}?week={week_offset}")
    else:
        form = AvailabilityForm()

    # Query entries specifically for the active week
    active_availabilities = Availability.objects.filter(
        user=request.user,
        week_start_date=selected_monday
    ).order_by("start_time")

    # Group availabilities by day
    grouped = {}
    for day, label in Availability.WeekDay.choices:
        grouped[label] = active_availabilities.filter(weekday=day)

    # Find when this specific week's schedule was set/updated
    last_updated = active_availabilities.order_by("-updated_at").first()

    context = {
        "form": form,
        "grouped": grouped,
        "selected_monday": selected_monday,
        "selected_sunday": selected_sunday,
        "week_offset": week_offset,
        "last_updated": last_updated.updated_at if last_updated else None,
    }
    return render(request, "dashboards/associate_availability.html", context)


@login_required
@role_required([UserRole.AMBASSADOR])
@require_POST
def associate_edit_availability(request, pk):
    availability = get_object_or_404(Availability, pk=pk, user=request.user)

    form = AvailabilityForm(request.POST, instance=availability)
    if form.is_valid():
        form.save()
        messages.success(request, "Availability updated.")
    else:
        for field, errors in form.errors.items():
            for error in errors:
                messages.error(request, f"Update failed: {error}")

    return redirect("dashboard:associate-availability")


@login_required
@role_required([UserRole.AMBASSADOR])
@require_POST
def associate_delete_availability(request, pk):
    availability = get_object_or_404(Availability, pk=pk, user=request.user)

    availability.delete()
    messages.success(request, "Availability removed.")

    return redirect("dashboard:associate-availability")


@login_required
@role_required([UserRole.AMBASSADOR])
def ambassador_client_workbench(request, client_id):
    """Operational management workspace layout for a specific active assignment tracking node."""
    client_user = get_object_or_404(User, id=client_id)
    profile = get_object_or_404(AmbassadorProfile, user=request.user)
    
    # Secure validation check: Verify this assignment belongs to the active agent session
    assignment = get_object_or_404(
        AmbassadorAssignment, 
        ambassador=profile, 
        client=client_user, 
        status='ASSIGNED'
    )
    
    # Handle document uploads on behalf of the client
    if request.method == 'POST':
        doc_type = request.POST.get('document_type')
        uploaded_file = request.FILES.get('document_file')
        
        if doc_type and uploaded_file:
            doc, created = ClientDocument.objects.update_or_create(
                client=client_user,
                document_type=doc_type,
                defaults={
                    'uploaded_by': request.user,
                    'file': uploaded_file,
                    'status': DocumentStatus.PENDING,
                    'rejection_reason': '',
                }
            )
            action_text = "uploaded" if created else "re-uploaded"
            messages.success(request, f"Proxy document ({doc.get_document_type_display()}) successfully {action_text}.")
            return redirect('dashboard:ambassador-client-workbench', client_id=client_user.id)

    # Dynamic document state compilation
    client_docs = ClientDocument.objects.filter(client=client_user).order_by('-uploaded_at')
    
    # Fetch dynamically required document codes based on client sector/package
    required_type_codes = get_required_document_types(client_user)
    
    # Filter out rejected documents for requirements evaluation
    valid_uploaded_docs = client_docs.exclude(status=DocumentStatus.REJECTED)
    uploaded_type_codes = set(valid_uploaded_docs.values_list('document_type', flat=True))
    
    # Build dropdown options and progress counters dynamically
    missing_types = []
    for code in required_type_codes:
        if code not in uploaded_type_codes:
            try:
                label = DocumentType(code).label
            except ValueError:
                label = code
            missing_types.append({'code': code, 'label': label})
            
    total_required = len(required_type_codes)
    total_uploaded = len([code for code in required_type_codes if code in uploaded_type_codes])
    
    context = {
        'assignment': assignment,
        'client_user': client_user,
        'client_docs': client_docs,
        'missing_types': missing_types,
        'total_uploaded': total_uploaded,
        'total_required': total_required,
    }
    return render(request, 'dashboards/ambassador_client_workbench.html', context)


@login_required
@role_required([UserRole.AMBASSADOR])
def ambassador_toggle_complete(request, assignment_id):
    """Toggles Ambassador sign-off status and checks if the payout can be executed."""
    assignment = get_object_or_404(AmbassadorAssignment, id=assignment_id, ambassador=request.user.ambassador_profile)
    
    assignment.ambassador_marked_complete = not assignment.ambassador_marked_complete
    assignment.ambassador_completed_at = timezone.now() if assignment.ambassador_marked_complete else None
    assignment.save()

    # Trigger dual-signoff gate evaluation engine execution rules
    assignment.check_and_finalize_payout()
    
    messages.success(request, "Verification status successfully updated.")
    return redirect('dashboard:ambassador-dashboard')


@login_required
@role_required([UserRole.AMBASSADOR])
def ambassador_clients(request):
    """
    Renders a dedicated directory of clients actively paired with the logged-in Ambassador.
    """
    # Safely evaluate active agent validation
    try:
        profile = request.user.ambassador_profile
        is_verified = profile.is_active_field_agent
    except AmbassadorProfile.DoesNotExist:
        profile = None
        is_verified = False

    clients = []

    # Only fetch active paired clients if the agent profile is verified active
    if is_verified:
        assignments = AmbassadorAssignment.objects.filter(
            ambassador=profile,
            status='ASSIGNED'
        ).select_related('client')
        
        # Extract the client User objects from the assignments
        clients = [assignment.client for assignment in assignments]

    context = {
        'profile': profile,
        'is_verified': is_verified,
        'clients': clients,
    }
    return render(request, 'dashboards/ambassador_clients.html', context)


@login_required
@role_required([UserRole.AMBASSADOR])
def ambassador_profile(request):
    """Displays and processes updates to contact info and verification uploads for Ambassadors."""
    profile, _ = AmbassadorProfile.objects.get_or_create(user=request.user)

    if request.method == 'POST':
        user_form = BaseUserProfileForm(request.POST, instance=request.user)
        profile_form = AmbassadorVerificationForm(request.POST, request.FILES, instance=profile)

        if user_form.is_valid() and profile_form.is_valid():
            with transaction.atomic():
                user_form.save()

                profile_obj = profile_form.save(commit=False)
                
                # Reset verification status back to PENDING if any verification document is replaced
                if any(k in request.FILES for k in ['id_card', 'verification_selfie']):
                    profile_obj.verification_status = AmbassadorProfile.VerificationStatus.PENDING
                    profile_obj.is_active_field_agent = False

                profile_obj.save()

            create_activity_log(
                user=request.user,
                category=LogCategory.PROFILE,
                description="Updated ambassador profile and verification documents."
            )
            messages.success(request, "Your profile details and credentials have been updated successfully.")
            return redirect('dashboard:ambassador-profile')
    else:
        user_form = BaseUserProfileForm(instance=request.user)
        profile_form = AmbassadorVerificationForm(instance=profile)

    context = {
        'user_form': user_form,
        'profile_form': profile_form,
        'profile': profile,
    }
    return render(request, 'dashboards/ambassador_profile.html', context)


@login_required
@role_required([UserRole.AMBASSADOR])
def associate_training_videos(request):
    videos = TrainingVideo.objects.filter(is_published=True).select_related("uploaded_by")
    context = {
        "videos": videos,
    }
    return render(request, "dashboards/associate_training_videos.html", context)


@login_required
@role_required([UserRole.AMBASSADOR])
def associate_training_video_detail(request, pk):
    video = get_object_or_404(
        TrainingVideo.objects.select_related("uploaded_by"), pk=pk, is_published=True
    )
    context = {
        "video": video,
    }
    return render(request, "dashboards/associate_training_video_detail.html", context)


@login_required
@role_required([UserRole.AMBASSADOR])
def associate_training_audios(request):
    audios = TrainingAudio.objects.filter(is_published=True).select_related("uploaded_by")
    context = {
        "audios": audios,
    }
    return render(request, "dashboards/associate_training_audios.html", context)


@login_required
@role_required([UserRole.AMBASSADOR])
def associate_training_audio_detail(request, pk):
    audio = get_object_or_404(
        TrainingAudio.objects.select_related("uploaded_by"), pk=pk, is_published=True
    )
    context = {
        "audio": audio,
    }
    return render(request, "dashboards/associate_training_audio_detail.html", context)


@login_required
@role_required([UserRole.AMBASSADOR])
def associate_training_documents(request):
    documents = TrainingDocument.objects.filter(is_published=True).select_related("uploaded_by")
    context = {
        "documents": documents, 
    }
    return render(request, "dashboards/associate_training_documents.html", context)


@login_required
@role_required([UserRole.AMBASSADOR])
def associate_training_document_detail(request, pk):
    document = get_object_or_404(
        TrainingDocument.objects.select_related("uploaded_by"), pk=pk, is_published=True
    )
    context = {
        "document": document,
    }
    return render(request, "dashboards/associate_training_document_detail.html", context)




#********************************************************** CLIENT DASHBOARD **************************************************#
#******************************************************************************************************************************#
# CLIENT Dashboard Overview
@login_required
@role_required([UserRole.USER])
def user_dashboard(request):
    """
    Manages the regular client dashboard workspace state.
    Handles multi-file onboarding uploads, associate assistance requests,
    and automatically transitions the view state when baseline docs are complete.
    """
    required_types = get_required_document_types(request.user)

    # --- PROCESS INCOMING FORM SUBMISSION ---
    if request.method == 'POST':
        files_saved = 0
        
        # Process File Uploads (Supports multiple files per document type)
        for doc_key in required_types:
            if doc_key in request.FILES:
                uploaded_files = request.FILES.getlist(doc_key)
                
                for uploaded_file in uploaded_files:
                    ClientDocument.objects.create(
                        client=request.user,
                        document_type=doc_key,
                        file=uploaded_file,
                        status=DocumentStatus.PENDING,
                        uploaded_by=request.user
                    )
                    files_saved += 1

        # Process Associate Assistance Request
        requires_associate = request.POST.get('requires_associate') == 'on'
        modality = request.POST.get('associate_modality', AmbassadorAssignment.AssistanceModality.REMOTE)

        if requires_associate:
            # Check if an active or unassigned/pending request already exists
            existing_assignment = AmbassadorAssignment.objects.filter(
                client=request.user,
                status__in=[
                    AmbassadorAssignment.TaskStatus.UNASSIGNED,
                    AmbassadorAssignment.TaskStatus.ASSIGNED,
                    AmbassadorAssignment.TaskStatus.COMPLETED,
                    AmbassadorAssignment.TaskStatus.CANCELLED,
                ]
            ).first()

            if not existing_assignment:
                # Get client's primary project if available
                primary_project = request.user.projects.first()
                
                # Create an UNASSIGNED request so it routes to Superadmin for assignment
                AmbassadorAssignment.objects.create(
                    client=request.user,
                    project=primary_project,
                    status=AmbassadorAssignment.TaskStatus.UNASSIGNED,
                    modality=modality,
                )
        
        if files_saved > 0 or requires_associate:
            messages.success(request, "Your onboarding details and documents have been updated.")
        else:
            messages.error(request, "No changes or files were selected.")
            
        return redirect('dashboard:user-dashboard')

    # --- EVALUATE & RENDER CURRENT VIEW STATE ---
    client_docs = request.user.documents.all()
    
    uploaded_dict = {}
    for doc in client_docs:
        # Normalize the enum or choice value to an uppercase string key
        key_clean = str(doc.document_type.value if hasattr(doc.document_type, 'value') else doc.document_type).upper()
        uploaded_dict.setdefault(key_clean, []).append(doc)
    
    total_required = len(required_types)
    # Count how many required categories have at least one valid uploaded document
    total_uploaded = client_docs.filter(
        document_type__in=required_types,
        status__in=[DocumentStatus.PENDING, DocumentStatus.APPROVED]
    ).exclude(file="").values('document_type').distinct().count()
    
    active_projects = request.user.projects.all()

    # Fetch any current associate assistance request (pending or assigned)
    existing_associate_request = AmbassadorAssignment.objects.filter(
        client=request.user,
        status__in=[
            AmbassadorAssignment.TaskStatus.UNASSIGNED,
            AmbassadorAssignment.TaskStatus.ASSIGNED,
            AmbassadorAssignment.TaskStatus.COMPLETED,
            AmbassadorAssignment.TaskStatus.CANCELLED,
        ]
    ).first()

    # Fetch assigned associate
    assignment = AmbassadorAssignment.objects.filter(
        client=request.user,
        status=AmbassadorAssignment.TaskStatus.ASSIGNED
    ).select_related('ambassador').first()

    context = {
        'uploaded_dict': uploaded_dict,
        'total_uploaded': total_uploaded,
        'total_required': total_required,
        'active_projects': active_projects,
        'required_types': required_types,
        'existing_associate_request': existing_associate_request,
        'assignment': assignment,
    }

    # If all baseline uploads are complete, swap out the template
    if total_uploaded >= total_required:
        recent_activities = request.user.activities.all()[:5]

        context = {
            "uploaded_dict": uploaded_dict,
            "recent_activities": recent_activities,
            "active_projects": active_projects,
            "existing_associate_request": existing_associate_request,
        }

        return render(request, "dashboards/user_tracking.html", context)
        
    return render(request, "dashboards/user.html", context)




@login_required
@role_required([UserRole.USER])
def user_payment_requests(request):
    """Full dedicated view for clients to review and pay custom payment requests."""
    user_requests = PaymentRequest.objects.filter(user=request.user)

    # Filter using enum choice values directly from model
    pending_requests = [
        r for r in user_requests 
        if r.status == PaymentRequest.StatusType.PENDING
    ]
    paid_requests = [
        r for r in user_requests 
        if r.status == PaymentRequest.StatusType.PAID
    ]
    cancelled_requests = [
        r for r in user_requests
        if not r.status == PaymentRequest.StatusType.PENDING and not r.status == PaymentRequest.StatusType.PAID
    ]

    total_outstanding = (
        user_requests.filter(
            status=PaymentRequest.StatusType.PENDING
        ).aggregate(
            total=Sum("amount")
        )["total"] or Decimal("0.00")
    )

    total_paid = (
        user_requests.filter(
            status=PaymentRequest.StatusType.PAID
        ).aggregate(
            total=Sum("amount")
        )["total"] or Decimal("0.00")
    )

    context = {
        "payment_requests": user_requests,
        "pending_requests": pending_requests,
        "paid_requests": paid_requests,
        "cancelled_requests": cancelled_requests,
        "total_outstanding": total_outstanding,
        "total_paid": total_paid,
        "paystack_public_key": settings.PAYSTACK_PUBLIC_KEY,
    }
    return render(request, "dashboards/user_payment_requests.html", context)



@login_required
@role_required([UserRole.USER])
def verify_custom_payment(request):
    reference = request.GET.get('reference')
    request_id = request.GET.get('request_id')

    if not reference or not request_id:
        messages.error(request, "Invalid payment verification parameters.")
        return redirect('dashboard:user-dashboard')

    # Look up by ID and user; reference will match the latest attempt's reference
    payment_req = get_object_or_404(
        PaymentRequest, 
        id=request_id, 
        user=request.user
    )

    # Idempotency check: if already processed, inform user and return early
    if payment_req.status == PaymentRequest.StatusType.PAID:
        messages.info(request, f"Payment for '{payment_req.service_name}' has already been verified.")
        return redirect('dashboard:user-dashboard')

    # Verify transaction with Paystack API
    url = f"https://api.paystack.co/transaction/verify/{reference}"
    headers = {"Authorization": f"Bearer {settings.PAYSTACK_SECRET_KEY}"}
    
    try:
        response = requests.get(url, headers=headers, timeout=10)
    except requests.RequestException:
        messages.error(request, "Unable to reach the payment gateway. Please try again or contact support.")
        return redirect('dashboard:user-dashboard')
    
    if response.status_code == 200:
        res_data = response.json()
        paystack_data = res_data.get('data', {})

        if paystack_data.get('status') == 'success':
            # Validate amount paid matches expected amount (converting pesewas/kobo to main currency unit)
            amount_paid = Decimal(str(paystack_data.get('amount', 0))) / Decimal('100')
            if amount_paid < payment_req.amount:
                messages.error(request, "Paid amount does not match the required payment request amount.")
                return redirect('dashboard:user-dashboard')

            # Atomic block prevents orphan AssessmentPackage records if Payment creation fails
            with transaction.atomic():
                # Update PaymentRequest instance
                payment_req.status = PaymentRequest.StatusType.PAID
                payment_req.reference = reference  # Ensure model holds the successful reference
                payment_req.save(update_fields=['status', 'reference', 'updated_at'])

                # Create the custom AssessmentPackage
                package_instance = AssessmentPackage.objects.create(
                    package_type=PackageType.CUSTOM,
                    custom_title=payment_req.service_name,
                    custom_price=payment_req.amount
                )

                # Store or retrieve the permanent Payment record using the successful reference
                Payment.objects.get_or_create(
                    ref=reference,
                    defaults={
                        'user': payment_req.user,
                        'amount': payment_req.amount,
                        'email': payment_req.user.email,
                        'verified': True,
                        'package': package_instance,
                        'business_name': getattr(payment_req.user, 'business_name', ''),
                    }
                )

            messages.success(request, f"Payment for '{payment_req.service_name}' verified successfully!")
            return redirect('dashboard:user-dashboard')

    messages.error(request, "Payment verification failed or was not completed. You may try again.")
    return redirect('dashboard:user-dashboard')



@login_required
@role_required([UserRole.USER])
# @mandatory_docs_required
def user_documents_vault(request):
    """
    Manages explicit standalone updates for baseline FDA document types.
    Supports sector switching by maintaining visibility for non-mandatory uploaded assets.
    """
    required_doc_types = get_required_document_types(request.user)
    required_keys = [dt.value for dt in required_doc_types]

    client_docs = request.user.documents.all()

    # Map uploaded non-supplementary documents into a dictionary mapping keys to lists of documents
    uploaded_dict = {}
    for doc in client_docs:
        if str(doc.document_type).upper() != DocumentType.SUPPLEMENTARY:
            key_clean = str(doc.document_type.value if hasattr(doc.document_type, 'value') else doc.document_type).upper()
            uploaded_dict.setdefault(key_clean, []).append(doc)

    def get_label_for_key(raw_key):
        if hasattr(DocumentType, 'choices'):
            choices_dict = dict(DocumentType.choices)
            if raw_key in choices_dict:
                return choices_dict[raw_key]
        return raw_key.replace('_', ' ').title()

    if request.method == 'POST':
        saved_count = 0

        # Iterate through keys in request.FILES to handle multiple file inputs
        for doc_key in request.FILES:
            if doc_key == 'attached_file':  # Skip supplementary form input
                continue

            doc_key_clean = str(doc_key).upper()
            uploaded_files = request.FILES.getlist(doc_key)

            # Check if any existing document in this category is approved (optional protection)
            existing_docs = uploaded_dict.get(doc_key_clean, [])
            if any(d.status == DocumentStatus.APPROVED for d in existing_docs):
                doc_label = get_label_for_key(doc_key_clean)
                messages.error(
                    request, 
                    f"Modifications blocked: Your {doc_label} contains an approved document and cannot be altered."
                )
                return redirect('dashboard:user-documents')

            for uploaded_file in uploaded_files:
                doc = ClientDocument.objects.create(
                    client=request.user,
                    document_type=doc_key_clean,
                    file=uploaded_file,
                    status=DocumentStatus.PENDING,
                    uploaded_by=request.user
                )
                saved_count += 1

                doc_label = doc.get_document_type_display() if hasattr(doc, 'get_document_type_display') else doc_key_clean
                create_activity_log(
                    user=request.user,
                    category=LogCategory.DOCUMENT,
                    description=f"Uploaded a new version of {doc_label}."
                )

        if saved_count > 0:
            messages.success(
                request, 
                f"Successfully uploaded and catalogued {saved_count} file(s) inside your portal."
            )
        return redirect('dashboard:user-documents')

    # Categorize Documents for Rendering
    active_required_documents = []
    for raw_key in required_keys:
        active_required_documents.append({
            'key': raw_key,
            'label': get_label_for_key(raw_key),
            'docs': uploaded_dict.get(raw_key, []),
            'is_required': True
        })

    other_uploaded_documents = []
    for key_str, docs in uploaded_dict.items():
        if key_str not in required_keys and any(d.file for d in docs):
            other_uploaded_documents.append({
                'key': key_str,
                'label': docs[0].get_document_type_display() if hasattr(docs[0], 'get_document_type_display') else get_label_for_key(key_str),
                'docs': docs,
                'is_required': False
            })

    supplementary_documents = client_docs.filter(document_type=DocumentType.SUPPLEMENTARY).order_by('id')

    context = {
        'active_required_documents': active_required_documents,
        'other_uploaded_documents': other_uploaded_documents,
        'supplementary_documents': supplementary_documents,
        'total_uploaded': client_docs.filter(file__isnull=False).exclude(file="").count(),
    }

    return render(request, "dashboards/user_documents.html", context)



# CLIENT Supplementary Documents Slot
@login_required
@role_required([UserRole.USER])
@mandatory_docs_required
def create_supplementary_slot(request):
    if request.method == 'POST':
        title = request.POST.get('custom_title', '').strip()

        if not title:
            messages.error(request, "Creating Supplmentary Document slot failed. You must provide a descriptive name.")
            return redirect('dashboard:user-documents')
        
        # Defensive Check: Does this client already have this exact custom slot?
        existing_slot = ClientDocument.objects.filter(
            client=request.user,
            document_type=DocumentType.SUPPLEMENTARY,
            custom_title__iexact=title
        ).exists()

        if existing_slot:
            messages.warning(request, f"A supplementary slot named '{title}' already exists in your portal.")
            return redirect('dashboard:user-documents')
        
        # If it passes the check, create it safely
        ClientDocument.objects.create(
            client=request.user,
            document_type=DocumentType.SUPPLEMENTARY,
            custom_title=title,
            status=DocumentStatus.PENDING
        )
        messages.success(request, f"New supplementary slot created for '{title}'.")

    return redirect('dashboard:user-documents')


# CLIENT Supplementary Documents Upload
@login_required
@role_required([UserRole.USER])
@mandatory_docs_required
def upload_document_asset(request, doc_id):
    """
    Processes the raw file multi-part file upload form binding for a targeted slot.
    Handles both traditional core entries and dynamically generated slots uniformly.
    """
    if request.method == 'POST' and request.FILES.get('attached_file'):
        # Secure catch boundary targeting strictly the active user context scope
        document = get_object_or_404(ClientDocument, id=doc_id, client=request.user)
        
        # Enforce validation locks on audited materials
        if document.status == DocumentStatus.APPROVED:
            messages.error(request, "This document is currently verified and locked.")
            return redirect('dashboard:user-documents')

        # Attach multi-part binary payload stream directly
        document.file = request.FILES['attached_file']
        document.status = DocumentStatus.PENDING  # Reset workflow routing state flags
        document.save()
        
        display_name = document.custom_title if document.document_type == DocumentType.SUPPLEMENTARY else document.get_document_type_display()
        
        # Log Custom Supplementary Submission activity record
        create_activity_log(
            user=request.user,
            category=LogCategory.DOCUMENT,
            description=f"Uploaded a document for: '{display_name}'."
        )
        
        messages.success(request, f"Document successfully uploaded for '{display_name}'.")
        
    return redirect('dashboard:user-documents')


@login_required
@role_required([UserRole.USER])
def client_project_dashboard(request, project_id):
    """
    Renders the read-only tracking and milestone overview matrix for the logged-in client.
    """
    # Enforce clear account level constraints by matching client=request.user
    project = get_object_or_404(
        ClientProject.objects.select_related('assigned_consultant')
        .prefetch_related('activities__notes_stream'),
        id=project_id,
        client=request.user
    )
    
    return render(request, 'dashboards/user_project_view.html', {
        'project': project
    })


@login_required
@role_required([UserRole.USER])
def assigned_associate_detail(request):
    """
    Displays the details of the associate assigned to the logged-in client.
    """
    # Fetch the active or assigned request for the logged-in client
    associate_request = AmbassadorAssignment.objects.filter(
        client=request.user
    ).select_related('ambassador', 'project').order_by('-created_at').first()

    # If no request exists or no associate has been assigned yet
    if not associate_request:
        messages.info(request, "You have not requested associate assistance.")
        return redirect('dashboard:user-dashboard') # Update with your client dashboard URL name

    if not associate_request.ambassador:
        messages.warning(request, "Your assistance request is currently pending assignment.")
        return redirect('dashboard:user-dashboard')

    context = {
        'assignment': associate_request,
        'associate': associate_request.ambassador,
    }
    return render(request, 'dashboards/user_assigned_associate.html', context)


# CLIENT Profile
@login_required
@role_required([UserRole.USER])
def user_profile(request):
    """Handles personal details update for regular client users."""
    if not getattr(request.user, 'is_regular_user', True):
        return redirect('dashboard:redirect-dashboard')

    if request.method == 'POST':
        form = ClientProfileForm(request.POST, instance=request.user)
        if form.is_valid():
            form.save()

            create_activity_log(
                user=request.user, 
                category=LogCategory.PROFILE, 
                description="Updated profile details."
            )
            messages.success(request, "Your profile details have been saved successfully!")
            return redirect('dashboard:user-profile')
    else:
        form = ClientProfileForm(instance=request.user)

    context = {
        "form": form,
    }
    return render(request, "dashboards/user_profile.html", context)



@login_required
@role_required([UserRole.USER])
def user_payment_history(request):
    # Retrieve payments associated directly with user OR by matching email
    payments = Payment.objects.filter(
        Q(user=request.user) | Q(email__iexact=request.user.email)
    ).order_by('-created_at')

    context = {
        'payments': payments,
    }
    return render(request, 'dashboards/user_payment_history.html', context)


@login_required
@role_required([UserRole.USER])
def user_toggle_assignment_completion(request, assignment_id):
    """Allows client to mark the current associate assignment as complete."""
    if request.method == 'POST':
        assignment = get_object_or_404(AmbassadorAssignment, id=assignment_id, client=request.user)
        
        # Toggle completion status
        if not assignment.client_marked_complete:
            assignment.client_marked_complete = True
            assignment.client_completed_at = timezone.now()
            messages.success(request, "You have marked this assignment as complete. Thank you!")
        else:
            assignment.client_marked_complete = False
            assignment.client_completed_at = None
            messages.info(request, "Completion status reopened.")

        assignment.save()

        assignment.check_and_finalize_payout()

    return redirect('dashboard:assigned-associate-detail')


@login_required
@role_required([UserRole.USER])
def user_request_change_associate(request, assignment_id):
    """Allows client to cancel current associate assignment with a reason and flag for admin reassignment."""
    if request.method == 'POST':
        assignment = get_object_or_404(AmbassadorAssignment, id=assignment_id, client=request.user)
        
        # Prevent cancelling if already marked complete by client
        if assignment.client_marked_complete:
            messages.error(request, "Completed assignments cannot be re-assigned.")
            return redirect('dashboard:my-associate')

        reason = request.POST.get('cancellation_reason', '').strip()
        if not reason:
            messages.error(request, "Please provide a reason for requesting a change.")
            return redirect('dashboard:assigned-associate-detail')

        # Update assignment state
        assignment.status = AmbassadorAssignment.TaskStatus.CANCELLED
        assignment.cancellation_reason = reason
        assignment.ambassador = None
        assignment.save()

        messages.success(request, "Your request has been submitted to the admin team for reassignment.")

    return redirect('dashboard:assigned-associate-detail')


@login_required
@role_required([UserRole.USER])
def business_profile_view(request):
    """View to display and edit client business profile metrics."""
    user = request.user

    if request.method == 'POST':
        form = BusinessProfileForm(request.POST, request.FILES, instance=user)
        if form.is_valid():
            form.save()
            messages.success(request, "Your business profile has been updated successfully.")
            return redirect('dashboard:business-profile')
        else:
            messages.error(request, "Please correct the errors below to update your profile.")
    else:
        form = BusinessProfileForm(instance=user)

    context = {
        'form': form,
        'user': user,
    }
    return render(request, 'dashboards/user_business_profile.html', context)


@csrf_exempt
@require_POST
def ingest_enquiry_webhook(request):
    expected_secret = getattr(settings, "ENQUIRY_WEBHOOK_SECRET", "")
    provided_secret = request.headers.get("X-Webhook-Secret", "")

    if not expected_secret or not hmac.compare_digest(expected_secret, provided_secret):
        return JsonResponse({"success": False, "error": "Unauthorized"}, status=401)

    try:
        payload = json.loads(request.body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JsonResponse({"success": False, "error": "Invalid JSON"}, status=400)

    required_fields = [
        "first_name",
        "last_name",
        "region",
        "address",
        "phone_number",
        "email",
        "company_name",
        "service_required",
        "service_type",
        "social_handle",
    ]
    missing = [field for field in required_fields if not payload.get(field)]
    if missing:
        return JsonResponse(
            {"success": False, "error": f"Missing required fields: {', '.join(missing)}"},
            status=400,
        )

    enquiry = Enquiry.objects.create(
        first_name=payload["first_name"].strip(),
        last_name=payload["last_name"].strip(),
        region=payload["region"],
        address=payload["address"].strip(),
        phone_number=payload["phone_number"].strip(),
        email=payload["email"].strip(),
        company_name=payload["company_name"].strip(),
        promocode=(payload.get("promocode") or "NONE").strip(),
        service_required=payload["service_required"],
        service_type=payload["service_type"],
        social_platform=payload.get("social_platform") or None,
        social_handle=payload["social_handle"].strip(),
        other_enquiry=payload.get("other_enquiry") or None,
        status="new",
    )

    return JsonResponse({"success": True, "portal_enquiry_id": enquiry.id}, status=201)

def test_enquiries_view(request):
    recent_enquiries = Enquiry.objects.order_by("-created_at")[:20]
    return render(
        request,
        "dashboards/test_received.html",
        {
            "enquiries": recent_enquiries,
            "total_count": Enquiry.objects.count(),
        },
    )