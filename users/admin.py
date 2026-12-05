from django.contrib import admin
from django.contrib.auth.admin import UserAdmin
from .models import User, Client, Project, Profile, ProjectAttachment, ProjectTask, TaskComment, LookupValue, ProjectTeamLeaderAssignment, TaskDeveloperAssignment, SubTask

class CustomUserAdmin(UserAdmin):
    list_display = ('id', 'username', 'email', 'profiles', 'status', 'is_staff')
    fieldsets = UserAdmin.fieldsets + (
        ('Extra info', {'fields': ('profiles', 'status')}),
    )

admin.site.register(User, CustomUserAdmin)


@admin.register(Client)
class ClientAdmin(admin.ModelAdmin):
    list_display = (
        'id', 'first_name', 'last_name', 'email_id', 'contact_no',
        'countries', 'is_active', 'created_at', 'modified_at',
    )
    list_filter = ('is_active', 'countries', 'created_at')
    search_fields = ('first_name', 'last_name', 'email_id', 'contact_no')
    readonly_fields = ('created_at', 'modified_at')


class ProjectAttachmentInline(admin.TabularInline):
    model = ProjectAttachment
    extra = 0
    readonly_fields = ('uploaded_at',)


@admin.register(Project)
class ProjectAdmin(admin.ModelAdmin):
    list_display = ('id', 'title', 'type', 'status', 'client', 'assigned_manager', 'is_active', 'date_of_completion')
    list_filter = ('status', 'type', 'is_active')
    search_fields = ('title', 'client__first_name', 'assigned_manager__username')
    inlines = [ProjectAttachmentInline]


@admin.register(Profile)
class ProfileAdmin(admin.ModelAdmin):
    list_display = ('id', 'name', 'is_default', 'created_at')
    search_fields = ('name',)
    list_filter = ('is_default',)

    def has_change_permission(self, request, obj=None):
        if obj and obj.is_default:
            return False
        return super().has_change_permission(request, obj)

@admin.register(ProjectTask)
class ProjectTaskAdmin(admin.ModelAdmin):
    list_display = ('id', 'title', 'project', 'get_assigned_to', 'status', 'priority', 'deadline_date', 'is_active')
    list_filter = ('is_active', 'status', 'priority')
    search_fields = ('title', 'project__title', 'developer_assignments__developer__email')
    readonly_fields = ('created_at', 'modified_at')

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related('developer_assignments__developer')

    @admin.display(description='Assigned To')
    def get_assigned_to(self, obj):
        return ", ".join(a.developer.email for a in obj.developer_assignments.filter(is_active=True))

@admin.register(TaskComment)
class TaskCommentAdmin(admin.ModelAdmin):
    list_display = ('id', 'task', 'user', 'hours_spent', 'is_active', 'created_at')
    list_filter = ('is_active',)
    search_fields = ('comment', 'task__title', 'user__email')
    readonly_fields = ('created_at', 'modified_at')

@admin.register(LookupValue)
class LookupValueAdmin(admin.ModelAdmin):
    list_display = ('id', 'category', 'name', 'is_default')
    list_filter = ('category', 'is_default')
    search_fields = ('name',)

    def has_change_permission(self, request, obj=None):
        if obj and obj.is_default:
            return False
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        if obj and obj.is_default:
            return False
        return super().has_delete_permission(request, obj)

admin.site.register(ProjectTeamLeaderAssignment)
admin.site.register(TaskDeveloperAssignment)
admin.site.register(SubTask)