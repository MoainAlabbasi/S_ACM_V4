"""
Views لتطبيق courses
S-ACM - Smart Academic Content Management System

تم تحديث هذا الملف لـ:
1. إصلاح ثغرة IDOR في FileDownloadView و FileViewView
2. إضافة التحقق من تسجيل الطالب في المقرر قبل السماح بالتحميل
"""

from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.contrib import messages
from django.views import View
from django.views.generic import TemplateView, ListView, DetailView, CreateView, UpdateView, DeleteView
from django.urls import reverse_lazy, reverse
from django.http import JsonResponse, HttpResponse, FileResponse
from django.db.models import Q, Count
from django.utils import timezone
from django.conf import settings
from django.core.exceptions import PermissionDenied
from pathlib import Path
import mimetypes
import logging

from .models import Course, CourseMajor, InstructorCourse, LectureFile
from .forms import CourseForm, LectureFileForm, CourseMajorFormSet
from .mixins import SecureFileDownloadMixin, FileAccessMixin, CourseEnrollmentMixin
from apps.accounts.models import User, UserActivity, Major, Level, Semester
from apps.accounts.views import AdminRequiredMixin, InstructorRequiredMixin, StudentRequiredMixin
from apps.notifications.models import NotificationManager
from apps.core.models import AuditLog

logger = logging.getLogger('courses')


# ========== Student Views ==========

class StudentDashboardView(LoginRequiredMixin, StudentRequiredMixin, TemplateView):
    """لوحة تحكم الطالب"""
    template_name = 'student_panel/dashboard.html'
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        student = self.request.user
        
        # المقررات الحالية
        context['current_courses'] = Course.objects.get_current_courses_for_student(student)
        
        # المقررات المؤرشفة
        context['archived_courses'] = Course.objects.get_archived_courses_for_student(student)
        
        # الإشعارات غير المقروءة
        from apps.notifications.models import NotificationManager
        context['unread_notifications'] = NotificationManager.get_unread_count(student)
        
        # آخر الملفات المرفوعة
        context['recent_files'] = LectureFile.objects.filter(
            course__in=context['current_courses'],
            is_visible=True,
            is_deleted=False
        ).order_by('-upload_date')[:5]
        
        return context


class StudentCourseListView(LoginRequiredMixin, StudentRequiredMixin, ListView):
    """قائمة مقررات الطالب"""
    template_name = 'student_panel/courses/list.html'
    context_object_name = 'courses'
    
    def get_queryset(self):
        student = self.request.user
        view_type = self.request.GET.get('view', 'current')
        
        if view_type == 'archived':
            return Course.objects.get_archived_courses_for_student(student)
        return Course.objects.get_current_courses_for_student(student)
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['view_type'] = self.request.GET.get('view', 'current')
        return context


class StudentCourseDetailView(LoginRequiredMixin, StudentRequiredMixin, CourseEnrollmentMixin, DetailView):
    """تفاصيل المقرر للطالب - مع التحقق من التسجيل"""
    model = Course
    template_name = 'student_panel/courses/detail.html'
    context_object_name = 'course'
    
    def get_object(self, queryset=None):
        """التحقق من صلاحية الوصول للمقرر"""
        course = super().get_object(queryset)
        # التحقق من تسجيل الطالب في المقرر
        self.check_course_access(self.request.user, course)
        return course
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        course = self.object
        
        # الملفات حسب النوع
        files = course.files.filter(is_visible=True, is_deleted=False)
        context['lectures'] = files.filter(file_type='Lecture')
        context['summaries'] = files.filter(file_type='Summary')
        context['exams'] = files.filter(file_type='Exam')
        context['assignments'] = files.filter(file_type='Assignment')
        context['references'] = files.filter(file_type='Reference')
        context['others'] = files.filter(file_type='Other')
        
        # المدرسين
        context['instructors'] = course.instructor_courses.select_related('instructor')
        
        return context


class FileDownloadView(SecureFileDownloadMixin, View):
    """
    تحميل الملفات بشكل آمن
    
    تم تأمين هذا العرض ضد ثغرة IDOR من خلال:
    1. التحقق من تسجيل الطالب في المقرر (المستوى + التخصص + الفصل الدراسي)
    2. التحقق من أن الملف مرئي (للطلاب)
    3. التحقق من أن الملف غير محذوف
    
    Security Fix: IDOR Vulnerability
    - قبل الإصلاح: أي طالب يمكنه تحميل أي ملف بمعرفة الـ ID
    - بعد الإصلاح: يتم التحقق من تسجيل الطالب في المقرر قبل السماح بالتحميل
    """
    
    def get(self, request, pk):
        user = request.user
        
        try:
            # استخدام get_secure_file للتحقق من جميع الصلاحيات
            # هذا يحل ثغرة IDOR بالتحقق من:
            # - تسجيل الطالب في المقرر (المستوى + التخصص + الفصل الدراسي)
            # - أن الملف مرئي (للطلاب)
            # - أن الملف غير محذوف
            require_visible = user.is_student()
            file_obj = self.get_secure_file(pk, require_visible=require_visible)
        except PermissionDenied as e:
            logger.warning(
                f"IDOR attempt blocked: User {user.academic_id} tried to access file {pk}. "
                f"Reason: {str(e)}"
            )
            messages.error(request, str(e) if str(e) else 'ليس لديك صلاحية الوصول لهذا الملف.')
            if user.is_student():
                return redirect('courses:student_dashboard')
            elif user.is_instructor():
                return redirect('courses:instructor_dashboard')
            return redirect('core:dashboard_redirect')
        
        # زيادة عداد التحميل
        file_obj.increment_download()
        
        # تسجيل النشاط
        UserActivity.objects.create(
            user=user,
            activity_type='download',
            description=f'تحميل ملف: {file_obj.title}',
            file_id=file_obj.id,
            ip_address=request.META.get('REMOTE_ADDR')
        )
        
        # إذا كان رابط خارجي
        if file_obj.content_type == 'external_link':
            return redirect(file_obj.external_link)
        
        # إذا كان ملف محلي
        if file_obj.local_file:
            file_path = file_obj.local_file.path
            content_type, _ = mimetypes.guess_type(file_path)
            response = FileResponse(
                open(file_path, 'rb'),
                content_type=content_type or 'application/octet-stream'
            )
            response['Content-Disposition'] = f'attachment; filename="{Path(file_path).name}"'
            return response
        
        messages.error(request, 'الملف غير موجود.')
        return redirect('courses:student_dashboard')


class FileViewView(SecureFileDownloadMixin, View):
    """
    عرض الملفات (للـ PDF والفيديو) بشكل آمن
    
    تم تأمين هذا العرض ضد ثغرة IDOR (نفس منطق FileDownloadView)
    """
    
    def get(self, request, pk):
        user = request.user
        
        try:
            require_visible = user.is_student()
            file_obj = self.get_secure_file(pk, require_visible=require_visible)
        except PermissionDenied as e:
            logger.warning(
                f"IDOR attempt blocked: User {user.academic_id} tried to view file {pk}. "
                f"Reason: {str(e)}"
            )
            messages.error(request, str(e) if str(e) else 'ليس لديك صلاحية الوصول لهذا الملف.')
            return redirect('courses:student_dashboard')
        
        # زيادة عداد المشاهدة
        file_obj.increment_view()
        
        # تسجيل النشاط
        UserActivity.objects.create(
            user=request.user,
            activity_type='view',
            description=f'عرض ملف: {file_obj.title}',
            file_id=file_obj.id,
            ip_address=request.META.get('REMOTE_ADDR')
        )
        
        context = {
            'file': file_obj,
            'course': file_obj.course
        }
        
        return render(request, 'courses/file_viewer.html', context)


# ========== Instructor Views ==========

class InstructorDashboardView(LoginRequiredMixin, InstructorRequiredMixin, TemplateView):
    """لوحة تحكم المدرس"""
    template_name = 'instructor_panel/dashboard.html'
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        instructor = self.request.user
        
        # المقررات المعينة
        context['my_courses'] = Course.objects.get_courses_for_instructor(instructor)
        
        # إحصائيات
        context['total_files'] = LectureFile.objects.filter(
            uploader=instructor,
            is_deleted=False
        ).count()
        
        context['total_downloads'] = LectureFile.objects.filter(
            uploader=instructor,
            is_deleted=False
        ).aggregate(total=Count('download_count'))['total'] or 0
        
        # آخر الملفات المرفوعة
        context['recent_uploads'] = LectureFile.objects.filter(
            uploader=instructor,
            is_deleted=False
        ).order_by('-upload_date')[:5]
        
        return context


class InstructorCourseListView(LoginRequiredMixin, InstructorRequiredMixin, ListView):
    """قائمة مقررات المدرس"""
    template_name = 'instructor_panel/courses/list.html'
    context_object_name = 'courses'
    
    def get_queryset(self):
        return Course.objects.get_courses_for_instructor(self.request.user)


class InstructorCourseDetailView(LoginRequiredMixin, InstructorRequiredMixin, DetailView):
    """تفاصيل المقرر للمدرس"""
    model = Course
    template_name = 'instructor_panel/courses/detail.html'
    context_object_name = 'course'
    
    def get_queryset(self):
        return Course.objects.get_courses_for_instructor(self.request.user)
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        course = self.object
        
        # جميع الملفات (بما فيها المخفية)
        files = course.files.filter(is_deleted=False)
        context['all_files'] = files
        context['visible_files'] = files.filter(is_visible=True)
        context['hidden_files'] = files.filter(is_visible=False)
        
        # إحصائيات
        context['total_downloads'] = sum(f.download_count for f in files)
        context['total_views'] = sum(f.view_count for f in files)
        
        # عدد الطلاب
        context['students_count'] = User.objects.filter(
            role__role_name='Student',
            major__in=course.course_majors.values_list('major', flat=True),
            level=course.level,
            account_status='active'
        ).count()
        
        return context


class FileUploadView(LoginRequiredMixin, InstructorRequiredMixin, CreateView):
    """رفع ملف جديد"""
    model = LectureFile
    form_class = LectureFileForm
    template_name = 'instructor_panel/files/upload.html'
    
    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['user'] = self.request.user
        return kwargs
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        course_id = self.request.GET.get('course')
        if course_id:
            context['selected_course'] = get_object_or_404(Course, pk=course_id)
        return context
    
    def form_valid(self, form):
        form.instance.uploader = self.request.user
        response = super().form_valid(form)
        
        # تسجيل النشاط
        UserActivity.objects.create(
            user=self.request.user,
            activity_type='upload',
            description=f'رفع ملف: {self.object.title}',
            file_id=self.object.id,
            ip_address=self.request.META.get('REMOTE_ADDR')
        )
        
        # إرسال إشعار للطلاب
        if self.object.is_visible:
            NotificationManager.create_file_upload_notification(
                self.object,
                self.object.course
            )
        
        messages.success(self.request, f'تم رفع الملف "{self.object.title}" بنجاح.')
        return response
    
    def get_success_url(self):
        return reverse('courses:instructor_course_detail', kwargs={'pk': self.object.course.pk})


class FileUpdateView(LoginRequiredMixin, InstructorRequiredMixin, UpdateView):
    """تحديث ملف"""
    model = LectureFile
    form_class = LectureFileForm
    template_name = 'instructor_panel/files/edit.html'
    
    def get_queryset(self):
        # المدرس يمكنه تعديل ملفاته فقط
        return LectureFile.objects.filter(uploader=self.request.user, is_deleted=False)
    
    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['user'] = self.request.user
        return kwargs
    
    def form_valid(self, form):
        response = super().form_valid(form)
        messages.success(self.request, f'تم تحديث الملف "{self.object.title}" بنجاح.')
        return response
    
    def get_success_url(self):
        return reverse('courses:instructor_course_detail', kwargs={'pk': self.object.course.pk})


class FileDeleteView(LoginRequiredMixin, InstructorRequiredMixin, View):
    """حذف ملف (Soft Delete)"""
    
    def post(self, request, pk):
        file_obj = get_object_or_404(LectureFile, pk=pk, uploader=request.user, is_deleted=False)
        
        # Soft delete
        file_obj.is_deleted = True
        file_obj.deleted_at = timezone.now()
        file_obj.save()
        
        # تسجيل في سجل التدقيق
        AuditLog.log(
            user=request.user,
            action='delete',
            model_name='LectureFile',
            object_id=file_obj.id,
            object_repr=str(file_obj),
            request=request
        )
        
        messages.success(request, f'تم حذف الملف "{file_obj.title}" بنجاح.')
        return redirect('courses:instructor_course_detail', pk=file_obj.course.pk)


class FileToggleVisibilityView(LoginRequiredMixin, InstructorRequiredMixin, View):
    """تبديل ظهور الملف"""
    
    def post(self, request, pk):
        file_obj = get_object_or_404(LectureFile, pk=pk, uploader=request.user, is_deleted=False)
        
        file_obj.is_visible = not file_obj.is_visible
        file_obj.save()
        
        status = 'مرئي' if file_obj.is_visible else 'مخفي'
        messages.success(request, f'تم تغيير حالة الملف "{file_obj.title}" إلى {status}.')
        
        # إرسال إشعار إذا تم جعل الملف مرئياً
        if file_obj.is_visible:
            NotificationManager.create_file_upload_notification(
                file_obj,
                file_obj.course
            )
        
        return redirect('courses:instructor_course_detail', pk=file_obj.course.pk)


# ========== Admin Course Management Views ==========

class AdminCourseListView(LoginRequiredMixin, AdminRequiredMixin, ListView):
    """قائمة المقررات للأدمن"""
    model = Course
    template_name = 'admin_panel/courses/list.html'
    context_object_name = 'courses'
    paginate_by = 20
    
    def get_queryset(self):
        queryset = Course.objects.select_related('level', 'semester')
        
        # فلترة
        level = self.request.GET.get('level')
        semester = self.request.GET.get('semester')
        search = self.request.GET.get('search')
        
        if level:
            queryset = queryset.filter(level_id=level)
        if semester:
            queryset = queryset.filter(semester_id=semester)
        if search:
            queryset = queryset.filter(
                Q(course_name__icontains=search) |
                Q(course_code__icontains=search)
            )
        
        return queryset.order_by('course_code')
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['levels'] = Level.objects.all()
        context['semesters'] = Semester.objects.all()
        return context


class AdminCourseCreateView(LoginRequiredMixin, AdminRequiredMixin, CreateView):
    """إنشاء مقرر جديد"""
    model = Course
    form_class = CourseForm
    template_name = 'admin_panel/courses/create.html'
    success_url = reverse_lazy('courses:admin_course_list')
    
    def form_valid(self, form):
        response = super().form_valid(form)
        
        AuditLog.log(
            user=self.request.user,
            action='create',
            model_name='Course',
            object_id=self.object.id,
            object_repr=str(self.object),
            request=self.request
        )
        
        messages.success(self.request, f'تم إنشاء المقرر "{self.object.course_name}" بنجاح.')
        return response


class AdminCourseUpdateView(LoginRequiredMixin, AdminRequiredMixin, UpdateView):
    """تحديث مقرر"""
    model = Course
    form_class = CourseForm
    template_name = 'admin_panel/courses/edit.html'
    success_url = reverse_lazy('courses:admin_course_list')
    
    def form_valid(self, form):
        response = super().form_valid(form)
        
        AuditLog.log(
            user=self.request.user,
            action='update',
            model_name='Course',
            object_id=self.object.id,
            object_repr=str(self.object),
            request=self.request
        )
        
        messages.success(self.request, f'تم تحديث المقرر "{self.object.course_name}" بنجاح.')
        return response


class AdminCourseDetailView(LoginRequiredMixin, AdminRequiredMixin, DetailView):
    """تفاصيل المقرر للأدمن"""
    model = Course
    template_name = 'admin_panel/courses/detail.html'
    context_object_name = 'course'
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        course = self.object
        
        context['files'] = course.files.filter(is_deleted=False)
        context['instructors'] = course.instructor_courses.select_related('instructor')
        context['majors'] = course.course_majors.select_related('major')
        
        # عدد الطلاب
        context['students_count'] = User.objects.filter(
            role__role_name='Student',
            major__in=course.course_majors.values_list('major', flat=True),
            level=course.level,
            account_status='active'
        ).count()
        
        return context


class AdminInstructorAssignView(LoginRequiredMixin, AdminRequiredMixin, View):
    """تعيين مدرس لمقرر"""
    template_name = 'admin_panel/courses/assign_instructor.html'
    
    def get(self, request, pk):
        course = get_object_or_404(Course, pk=pk)
        instructors = User.objects.filter(role__role_name='Instructor', account_status='active')
        assigned = course.instructor_courses.values_list('instructor_id', flat=True)
        
        context = {
            'course': course,
            'instructors': instructors,
            'assigned': list(assigned)
        }
        return render(request, self.template_name, context)
    
    def post(self, request, pk):
        course = get_object_or_404(Course, pk=pk)
        instructor_ids = request.POST.getlist('instructors')
        
        # حذف التعيينات القديمة
        InstructorCourse.objects.filter(course=course).delete()
        
        # إنشاء التعيينات الجديدة
        for idx, instructor_id in enumerate(instructor_ids):
            InstructorCourse.objects.create(
                course=course,
                instructor_id=instructor_id,
                is_primary=(idx == 0)  # الأول هو الرئيسي
            )
        
        AuditLog.log(
            user=request.user,
            action='update',
            model_name='InstructorCourse',
            object_id=course.id,
            object_repr=f'تعيين مدرسين لـ {course}',
            changes={'instructors': instructor_ids},
            request=request
        )
        
        messages.success(request, f'تم تحديث المدرسين للمقرر "{course.course_name}" بنجاح.')
        return redirect('courses:admin_course_detail', pk=course.pk)


class AdminCourseMajorView(LoginRequiredMixin, AdminRequiredMixin, View):
    """ربط المقرر بالتخصصات"""
    template_name = 'admin_panel/courses/assign_majors.html'
    
    def get(self, request, pk):
        course = get_object_or_404(Course, pk=pk)
        majors = Major.objects.filter(is_active=True)
        assigned = course.course_majors.values_list('major_id', flat=True)
        
        context = {
            'course': course,
            'majors': majors,
            'assigned': list(assigned)
        }
        return render(request, self.template_name, context)
    
    def post(self, request, pk):
        course = get_object_or_404(Course, pk=pk)
        major_ids = request.POST.getlist('majors')
        
        # حذف الربط القديم
        CourseMajor.objects.filter(course=course).delete()
        
        # إنشاء الربط الجديد
        for major_id in major_ids:
            CourseMajor.objects.create(course=course, major_id=major_id)
        
        AuditLog.log(
            user=request.user,
            action='update',
            model_name='CourseMajor',
            object_id=course.id,
            object_repr=f'ربط تخصصات لـ {course}',
            changes={'majors': major_ids},
            request=request
        )
        
        messages.success(request, f'تم تحديث التخصصات للمقرر "{course.course_name}" بنجاح.')
        return redirect('courses:admin_course_detail', pk=course.pk)
