from django import forms
from django.contrib.auth import get_user_model
from .models import AmbassadorProfile, ConsultantProfile, Availability, TrainingVideo, TrainingAudio, TrainingDocument, extract_youtube_id


ALLOWED_VIDEO_EXTENSIONS = (".mp4", ".webm", ".ogg", ".mov")
ALLOWED_AUDIO_EXTENSIONS = (".mp3", ".wav", ".ogg", ".m4a", ".aac")
ALLOWED_DOCUMENT_EXTENSIONS = (".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".txt", ".csv")

User = get_user_model()


class TailwindFormMixin:
    """Reusable mixin to inject styled Tailwind classes across management forms."""
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        base_input = "w-full px-4 py-2.5 rounded-xl border border-slate-300 focus:ring-2 focus:ring-pink-500/20 focus:border-pink-500 outline-none transition-all text-sm"
        
        for field_name, field in self.fields.items():
            if isinstance(field.widget, (forms.FileInput,)):
                field.widget.attrs['class'] = 'block w-full text-sm text-slate-500 file:mr-4 file:py-2 file:px-4 file:rounded-xl file:border-0 file:text-sm file:font-semibold file:bg-pink-50 file:text-pink-700 hover:file:bg-pink-100'
            elif isinstance(field.widget, forms.CheckboxInput):
                field.widget.attrs['class'] = 'w-5 h-5 accent-pink-600 rounded cursor-pointer'
            elif isinstance(field.widget, forms.Textarea):
                field.widget.attrs['class'] = f"{base_input} resize-none"
            else:
                field.widget.attrs['class'] = base_input


class BaseUserProfileForm(TailwindFormMixin, forms.ModelForm):
    """Base form for updating standard contact details across user roles."""
    class Meta:
        model = User
        fields = ['first_name', 'last_name', 'whatsapp_number', 'alternative_number', 'location', 'region']
        widgets = {
            'whatsapp_number': forms.TextInput(attrs={'placeholder': '+233...'}),
            'alternative_number': forms.TextInput(attrs={'placeholder': 'Optional line'}),
        }


class ClientProfileForm(BaseUserProfileForm):
    """
    Profile form specifically for regular Client/User accounts.
    Inherits fields from BaseUserProfileForm. Add extra client-only fields here if needed.
    """
    pass


class AmbassadorVerificationForm(TailwindFormMixin, forms.ModelForm):
    """Handles verification media upload requirements for Ambassadors."""
    class Meta:
        model = AmbassadorProfile
        fields = ['avatar', 'id_card', 'verification_selfie', 'bio']
        widgets = {
            'bio': forms.Textarea(attrs={'rows': 3, 'placeholder': 'Tell us briefly about your experience...'}),
        }


class ConsultantVerificationForm(TailwindFormMixin, forms.ModelForm):
    """Handles verification media upload requirements for Consultants."""
    class Meta:
        model = ConsultantProfile
        fields = ['cv', 'id_card', 'verification_selfie', 'bio']
        widgets = {
            'bio': forms.Textarea(attrs={'rows': 3, 'placeholder': 'Tell us briefly about your experience...'}),
        }


class AdminUserManagementForm(TailwindFormMixin, forms.ModelForm):
    """Allows Superadmin/Admin to update core credentials, role, and active status."""
    class Meta:
        model = User
        fields = ['first_name', 'last_name', 'email', 'whatsapp_number', 'alternative_number', 'role', 'is_active', 'is_staff', 'company_logo', 'business_name', 'sector', 'region', 'location']
        widgets = {
            'whatsapp_number': forms.TextInput(attrs={'placeholder': '02441234567'}),
            'alternative_number': forms.TextInput(attrs={'placeholder': '02441234567'}),
        }

    def clean_email(self):
        """Ensure email uniqueness excluding current instance."""
        email = self.cleaned_data.get('email')
        if email:
            email = email.lower()
            if User.objects.filter(email=email).exclude(pk=self.instance.pk).exists():
                raise forms.ValidationError("Another account with this email address already exists.")
        return email


class BusinessProfileForm(forms.ModelForm):
    """Form to allow clients to update their company and sector details."""
    class Meta:
        model = User
        fields = ['business_name', 'company_logo', 'sector', 'region', 'whatsapp_number']
        widgets = {
            'business_name': forms.TextInput(attrs={
                'class': 'w-full rounded-lg border border-slate-300 px-4 py-2.5 text-sm focus:border-pink-500 focus:ring-1 focus:ring-pink-500 transition',
                'placeholder': 'e.g., Pneuma Food Scientifics'
            }),
            'company_logo': forms.FileInput(attrs={
                'class': 'w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-pink-500 focus:ring-1 focus:ring-pink-500 transition text-slate-500 file:mr-4 file:py-1.5 file:px-3 file:rounded-md file:border-0 file:text-xs file:font-semibold file:bg-pink-50 file:text-pink-700 hover:file:bg-pink-100 cursor-pointer',
                'accept': 'image/*'
            }),
            'sector': forms.Select(attrs={
                'class': 'w-full rounded-lg border border-slate-300 px-4 py-2.5 text-sm focus:border-pink-500 focus:ring-1 focus:ring-pink-500 transition bg-white'
            }),
            'region': forms.Select(attrs={
                'class': 'w-full rounded-lg border border-slate-300 px-4 py-2.5 text-sm focus:border-pink-500 focus:ring-1 focus:ring-pink-500 transition bg-white'
            }),
            'whatsapp_number': forms.TextInput(attrs={
                'class': 'w-full rounded-lg border border-slate-300 px-4 py-2.5 text-sm focus:border-pink-500 focus:ring-1 focus:ring-pink-500 transition',
                'placeholder': 'e.g., 0501234567'
            }),
        }


# Availability Form
class AvailabilityForm(forms.ModelForm):
    class Meta:
        model = Availability
        fields = ("weekday", "start_time", "end_time",)

        widgets = {
            "weekday": forms.Select(attrs={"class": "w-full rounded-lg border-slate-300"}),
            "start_time": forms.TimeInput(attrs={"type": "time", "class": "w-full rounded-lg border-slate-300"}),
            "end_time": forms.TimeInput(attrs={"type": "time", "class": "w-full rounded-lg border-slate-300"}),
        }

    def clean(self):
        cleaned = super().clean()

        start = cleaned.get("start_time")
        end = cleaned.get("end_time")

        if start and end and end <= start:
            raise forms.ValidationError(
                "End time must be later than the start time."
            )

        return cleaned


class TrainingVideoForm(forms.ModelForm):
    class Meta:
        model = TrainingVideo
        fields = ["title", "description", "video_file", "youtube_url", "is_published"]
        widgets = {
            "title": forms.TextInput(
                attrs={
                    "placeholder": "e.g., Onboarding Walkthrough Part 1",
                    "class": "w-full rounded-xl bg-slate-950 border border-slate-800 px-4 py-2.5 text-sm text-slate-200 placeholder-slate-500 focus:border-pink-500 focus:outline-none",
                }
            ),
            "description": forms.Textarea(
                attrs={
                    "rows": 3,
                    "placeholder": "Optional summary or notes for trainees...",
                    "class": "w-full rounded-xl bg-slate-950 border border-slate-800 px-4 py-2.5 text-sm text-slate-200 placeholder-slate-500 focus:border-pink-500 focus:outline-none",
                }
            ),
            "video_file": forms.ClearableFileInput(
                attrs={
                    "accept": "video/mp4,video/webm,video/ogg,video/quicktime",
                    "class": "block w-full text-sm text-slate-400 file:mr-4 file:py-2.5 file:px-4 file:rounded-xl file:border-0 file:text-xs file:font-semibold file:bg-pink-500/10 file:text-pink-400 hover:file:bg-pink-500/20 cursor-pointer rounded-xl bg-slate-950 border border-slate-800 p-1.5",
                }
            ),
            "youtube_url": forms.URLInput(
                attrs={
                    "placeholder": "https://www.youtube.com/watch?v=... or https://youtu.be/...",
                    "class": "w-full rounded-xl bg-slate-950 border border-slate-800 px-4 py-2.5 text-sm text-slate-200 placeholder-slate-500 focus:border-pink-500 focus:outline-none",
                }
            ),
            "is_published": forms.CheckboxInput(
                attrs={
                    "class": "h-4 w-4 rounded border-slate-700 bg-slate-950 text-pink-500 focus:ring-pink-500",
                }
            ),
        }

    def clean_video_file(self):
        video = self.cleaned_data.get("video_file")
        if video and not video.name.lower().endswith(ALLOWED_VIDEO_EXTENSIONS):
            raise forms.ValidationError(
                "Unsupported video format. Please upload an MP4, WebM, OGG, or MOV file."
            )
        return video

    def clean_youtube_url(self):
        url = (self.cleaned_data.get("youtube_url") or "").strip()
        if url and not extract_youtube_id(url):
            raise forms.ValidationError("Please enter a valid YouTube video URL.")
        return url

    def clean(self):
        cleaned_data = super().clean()
        video_file = cleaned_data.get("video_file")
        youtube_url = cleaned_data.get("youtube_url")
        existing_file = self.instance.video_file if self.instance and self.instance.pk else None

        if not video_file and not existing_file and not youtube_url:
            raise forms.ValidationError(
                "Provide either a video file upload or a YouTube URL."
            )
        return cleaned_data


class TrainingAudioForm(forms.ModelForm):
    class Meta:
        model = TrainingAudio
        fields = ["title", "description", "audio_file", "is_published"]
        widgets = {
            "title": forms.TextInput(
                attrs={
                    "placeholder": "e.g., Client Discovery Call Breakdown",
                    "class": "w-full rounded-xl bg-slate-950 border border-slate-800 px-4 py-2.5 text-sm text-slate-200 placeholder-slate-500 focus:border-pink-500 focus:outline-none",
                }
            ),
            "description": forms.Textarea(
                attrs={
                    "rows": 3,
                    "placeholder": "Optional notes, timestamps, or key takeaways...",
                    "class": "w-full rounded-xl bg-slate-950 border border-slate-800 px-4 py-2.5 text-sm text-slate-200 placeholder-slate-500 focus:border-pink-500 focus:outline-none",
                }
            ),
            "audio_file": forms.ClearableFileInput(
                attrs={
                    "accept": "audio/mpeg,audio/wav,audio/ogg,audio/mp4,audio/x-m4a,audio/aac",
                    "class": "block w-full text-sm text-slate-400 file:mr-4 file:py-2.5 file:px-4 file:rounded-xl file:border-0 file:text-xs file:font-semibold file:bg-pink-500/10 file:text-pink-400 hover:file:bg-pink-500/20 cursor-pointer rounded-xl bg-slate-950 border border-slate-800 p-1.5",
                }
            ),
            "is_published": forms.CheckboxInput(
                attrs={
                    "class": "h-4 w-4 rounded border-slate-700 bg-slate-950 text-pink-500 focus:ring-pink-500",
                }
            ),
        }

    def clean_audio_file(self):
        audio = self.cleaned_data.get("audio_file")
        if audio and not audio.name.lower().endswith(ALLOWED_AUDIO_EXTENSIONS):
            raise forms.ValidationError(
                "Unsupported audio format. Please upload an MP3, WAV, OGG, M4A, or AAC file."
            )
        return audio



class TrainingDocumentForm(forms.ModelForm):
    class Meta:
        model = TrainingDocument
        fields = ["title", "description", "document_file", "is_published"]
        widgets = {
            "title": forms.TextInput(
                attrs={
                    "placeholder": "e.g., Standard Operating Procedures Guide",
                    "class": "w-full rounded-xl bg-slate-950 border border-slate-800 px-4 py-2.5 text-sm text-slate-200 placeholder-slate-500 focus:border-pink-500 focus:outline-none",
                }
            ),
            "description": forms.Textarea(
                attrs={
                    "rows": 3,
                    "placeholder": "Optional overview, version notes, or instructions...",
                    "class": "w-full rounded-xl bg-slate-950 border border-slate-800 px-4 py-2.5 text-sm text-slate-200 placeholder-slate-500 focus:border-pink-500 focus:outline-none",
                }
            ),
            "document_file": forms.ClearableFileInput(
                attrs={
                    "accept": ".pdf,.doc,.docx,.xls,.xlsx,.ppt,.pptx,.txt,.csv",
                    "class": "block w-full text-sm text-slate-400 file:mr-4 file:py-2.5 file:px-4 file:rounded-xl file:border-0 file:text-xs file:font-semibold file:bg-pink-500/10 file:text-pink-400 hover:file:bg-pink-500/20 cursor-pointer rounded-xl bg-slate-950 border border-slate-800 p-1.5",
                }
            ),
            "is_published": forms.CheckboxInput(
                attrs={
                    "class": "h-4 w-4 rounded border-slate-700 bg-slate-950 text-pink-500 focus:ring-pink-500",
                }
            ),
        }

    def clean_document_file(self):
        doc = self.cleaned_data.get("document_file")
        if doc and not doc.name.lower().endswith(ALLOWED_DOCUMENT_EXTENSIONS):
            raise forms.ValidationError(
                "Unsupported document format. Please upload a PDF, Word, Excel, PowerPoint, TXT, or CSV file."
            )
        return doc