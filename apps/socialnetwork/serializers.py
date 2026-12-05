from rest_framework import serializers
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.contrib.auth import get_user_model
from django.utils import timezone

from apps.socialnetwork.models import (
    Photo, Video, Poll, PollOption, Vote, Comment, Like, SocialPost, PostMedia,
    UserBlock, PostReport
)

User = get_user_model()



# class UserMinimalSerializer(serializers.ModelSerializer):
#     class Meta:
#         model = User
#         fields = ['id', 'email', 'username' ]

class UserMinimalSerializer(serializers.ModelSerializer):
    profile_picture = serializers.SerializerMethodField()
    first_name = serializers.SerializerMethodField()
    last_name = serializers.SerializerMethodField()
    
    
    class Meta:
        model = User
        fields = ['id', 'email', 'username', 'profile_picture', 'first_name', 'last_name']
    
    def get_profile_picture(self, obj): 
        if hasattr(obj, 'profile') and obj.profile.profile_image:
            request = self.context.get('request')
            if request is not None:
                return request.build_absolute_uri(obj.profile.profile_image.url)
            return obj.profile.profile_image.url
        return None
    
    def get_first_name(self, obj):
        if hasattr(obj, 'profile'):
            first_name = obj.profile.first_name or ''
            if first_name.strip():
                return first_name
        return getattr(obj, 'first_name', '') or ''
    
    def get_last_name(self, obj):
        if hasattr(obj, 'profile'):
            last_name = obj.profile.last_name or ''
            if last_name.strip():
                return last_name
        return getattr(obj, 'last_name', '') or ''

    

class CommentSerializer(serializers.ModelSerializer):
    user = UserMinimalSerializer(read_only=True)
    replies = serializers.SerializerMethodField()
    # New fields for frontend
    has_liked = serializers.SerializerMethodField()
    has_disliked = serializers.SerializerMethodField()
    
    class Meta:
        model = Comment
        # Add new count and status fields to the list
        fields = [
            'id', 'user', 'content', 'parent', 'created_at', 
            'likes_count', 'dislikes_count', 'has_liked', 'has_disliked', 'replies'
        ]
        read_only_fields = ['id', 'user', 'created_at', 'likes_count', 'dislikes_count']
    def get_replies(self, obj):
        if obj.replies.exists():
            return CommentSerializer(obj.replies.all(), many=True).data
        return []
    
    def get_has_liked(self, obj):
        return self._get_user_reaction(obj, 'LIKE')

    def get_has_disliked(self, obj):
        return self._get_user_reaction(obj, 'DISLIKE')

    def _get_user_reaction(self, obj, r_type):
        request = self.context.get('request')
        if request and request.user.is_authenticated:
            from apps.socialnetwork.models import CommentReaction
            return CommentReaction.objects.filter(
                user=request.user, comment=obj, reaction_type=r_type
            ).exists()
        return False


class LikeSerializer(serializers.ModelSerializer):
    user = UserMinimalSerializer(read_only=True)
    
    class Meta:
        model = Like
        fields = ['id', 'user', 'created_at']
        read_only_fields = ['id', 'user', 'created_at']


class PollOptionSerializer(serializers.ModelSerializer):
    class Meta:
        model = PollOption
        fields = ['id', 'text', 'votes_count']
        read_only_fields = ['id', 'votes_count']


class PhotoSerializer(serializers.ModelSerializer):
    # user = UserMinimalSerializer(read_only=True)
    likes_count = serializers.IntegerField(read_only=True)
    comments_count = serializers.IntegerField(read_only=True)
    has_liked = serializers.SerializerMethodField()
    image = serializers.SerializerMethodField()
    comments_enabled = serializers.BooleanField(default=True)
    has_liked = serializers.SerializerMethodField()
    
    class Meta:
        model = Photo
        fields = [
            'id', 'caption',  'image', 'created_at',
            'updated_at', 'likes_count', 'comments_count', 
            'external_link', 'internal_deep_link', 
            'has_liked', 'comments_enabled',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at', 'likes_count', 'comments_count']
    
    def get_image(self, obj):
        try:
            if obj.image:
                request = self.context.get('request')
                if request is not None:
                    return request.build_absolute_uri(obj.image.url)
                return obj.image.url
        except Exception:
            pass
        return None
    
    def get_has_liked(self, obj):
        request = self.context.get('request')
        if request and request.user.is_authenticated:
            content_type = ContentType.objects.get_for_model(Photo)
            return Like.objects.filter(
                user=request.user,
                content_type=content_type,
                object_id=obj.id
            ).exists()
        return False


# New serializer for photo uploads
class PhotoUploadSerializer(serializers.ModelSerializer):
    # Explicitly define the image field to handle file upload issues
    image = serializers.ImageField(required=True)
    
    class Meta:
        model = Photo
        fields = ['image', 'caption', 'location', 'external_link', 'internal_deep_link', 'visible_to_staff', 'visible_to_clients']
        
    def validate_image(self, value):
        if not value:
            raise serializers.ValidationError("Image file is required.")
        if value.size > 10 * 1024 * 1024:
            raise serializers.ValidationError("Image file too large. Maximum size is 10MB.")
        return value


class PhotoDetailSerializer(PhotoSerializer):
    comments = serializers.SerializerMethodField()
    liked_by = serializers.SerializerMethodField()
    profile_picture = serializers.SerializerMethodField()
    
    class Meta(PhotoSerializer.Meta):
        fields = PhotoSerializer.Meta.fields + ['comments', 'liked_by', 'profile_picture']
    
    def get_comments(self, obj):
        content_type = ContentType.objects.get_for_model(Photo)
        comments = Comment.objects.filter(
            content_type=content_type,
            object_id=obj.id,
            parent=None  # only getting the top level comments of that post
        ).order_by('-created_at')
        return CommentSerializer(comments, many=True).data
    
    def get_liked_by(self, obj):
        content_type = ContentType.objects.get_for_model(Photo)
        likes = Like.objects.filter(content_type=content_type, object_id=obj.id).select_related('user')[:10]
        return [
            {
                'id': like.user.id,
                'username': like.user.username,
                'email': like.user.email,
                'profile_picture': like.user.profile_picture
            }
            for like in likes
        ]

    def get_profile_picture(self, user):
        return user.profile_picture


class VideoSerializer(serializers.ModelSerializer):
    # user = UserMinimalSerializer(read_only=True)
    video_file = serializers.SerializerMethodField()
    has_liked = serializers.SerializerMethodField()
    comments_enabled = serializers.BooleanField(default=True)

    class Meta:
        model = Video
        fields = [
            'id', 'caption',
            'video_file',
            'duration', 'created_at', 'updated_at', 
            'likes_count',
            'comments_count', 'external_link', 'internal_deep_link',
            'has_liked', 'comments_enabled',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at', 'likes_count', 'comments_count']
    
    def get_video_file(self, obj):
        try:
            if obj.video_file:
                request = self.context.get('request')
                if request is not None:
                    return request.build_absolute_uri(obj.video_file.url)
                return obj.video_file.url
        except Exception:
            pass
        return None
    
    def get_has_liked(self, obj):
        request = self.context.get('request')
        if request and request.user.is_authenticated:
            content_type = ContentType.objects.get_for_model(Video)
            return Like.objects.filter(
                user=request.user,
                content_type=content_type,
                object_id=obj.id
            ).exists()
        return False


# New serializer for video uploads
class VideoUploadSerializer(serializers.ModelSerializer):
    # Explicitly define the video_file field to handle file upload issues c
    video_file = serializers.FileField(required=True)
    
    class Meta:
        model = Video
        fields = ['video_file', 'caption', 'location', 'external_link', 'internal_deep_link', 'visible_to_staff', 'visible_to_clients']
        
    def validate_video_file(self, value):
        # Check if file is provided
        if not value:
            raise serializers.ValidationError("No video file provided")
        
        # Get file size in MB
        file_size = value.size / (1024 * 1024)  # Convert bytes to MB
        
        # Set a higher limit for videos (5GB)
        max_size_mb = 5120  # 5GB limit (increased from 2GB)
        
        if file_size > max_size_mb:
            raise serializers.ValidationError(f"Video file too large. Maximum size is {max_size_mb}MB.")
        
        return value


class VideoDetailSerializer(VideoSerializer):
    comments = serializers.SerializerMethodField()
    liked_by = serializers.SerializerMethodField()
    profile_picture = serializers.SerializerMethodField()
    
    class Meta(VideoSerializer.Meta):
        fields = VideoSerializer.Meta.fields + ['comments', 'liked_by', 'profile_picture']
    
    def get_comments(self, obj):
        content_type = ContentType.objects.get_for_model(Video)
        comments = Comment.objects.filter(
            content_type=content_type,
            object_id=obj.id,
            parent=None  # only getting the top level comments
        ).order_by('-created_at')
        return CommentSerializer(comments, many=True).data
    def get_liked_by(self, obj):
        content_type = ContentType.objects.get_for_model(Video)
        likes = Like.objects.filter(content_type=content_type, object_id=obj.id).select_related('user')[:10]
        return [
            {
                'id': like.user.id,
                'username': like.user.username,
                'email': like.user.email,
                'profile_picture': like.user.profile_picture
            }
            for like in likes
        ]

    def get_profile_picture(self, user):
        return user.profile_picture


class PollSerializer(serializers.ModelSerializer):
    user = UserMinimalSerializer(read_only=True)
    options = PollOptionSerializer(many=True)
    likes_count = serializers.IntegerField(read_only=True)
    comments_count = serializers.IntegerField(read_only=True)
    has_liked = serializers.SerializerMethodField()
    has_voted = serializers.SerializerMethodField()
    last_voted_option = serializers.SerializerMethodField()
    # comments_enabled = serializers.BooleanField(default=True)
    
    class Meta:
        model = Poll
        fields = [
            'id', 'question', 'options', 'user',
            'end_date', 'is_multiple_choice', 'created_at', 'updated_at', 
            'likes_count', 'comments_count', 
            'external_link', 'internal_deep_link',
            'has_liked','has_voted',
            'visible_to_staff', 'visible_to_clients','last_voted_option',
        ]
        read_only_fields = ['id', 'user','created_at', 'updated_at', 'likes_count', 'comments_count']
    
    def get_has_liked(self, obj):
        request = self.context.get('request')
        if request and request.user.is_authenticated:
            content_type = ContentType.objects.get_for_model(Poll)
            return Like.objects.filter(
                user=request.user,
                content_type=content_type,
                object_id=obj.id
            ).exists()
        return False
    
    def get_last_voted_option(self, obj):
        request = self.context.get('request')
        if request and request.user.is_authenticated:
            try:
                vote = Vote.objects.filter(user=request.user, poll=obj).last()
                if vote:
                    return PollOptionSerializer(vote.option).data
            except Vote.DoesNotExist:
                return None
        return None
    
    def get_has_voted(self, obj):
        request = self.context.get('request')
        if request and request.user.is_authenticated:
            return Vote.objects.filter(user=request.user, poll=obj).exists()
        return False
    
    @transaction.atomic
    def create(self, validated_data):
        options_data = validated_data.pop('options', [])
        poll = Poll.objects.create(**validated_data)
        
        for option_data in options_data:
            option = PollOption.objects.create(**option_data)
            poll.options.add(option)
        
        return poll
    
    @transaction.atomic
    def update(self, instance, validated_data):
        options_data = validated_data.pop('options', None)
        
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()
        
        
        if options_data is not None:
           
            current_options = {option.id: option for option in instance.options.all()}
            option_ids_to_keep = []
            
            for option_data in options_data:
                option_id = option_data.get('id')
                
                if option_id and option_id in current_options:
                    # Update existing option
                    option = current_options[option_id] #updating the existing option
                    for attr, value in option_data.items():
                        setattr(option, attr, value)
                    option.save()
                    option_ids_to_keep.append(option_id)
                else:
                    
                    option = PollOption.objects.create(**option_data) # creating new options
                    instance.options.add(option)
            
            for option_id, option in current_options.items():
                if option_id not in option_ids_to_keep:
                    instance.options.remove(option)
                    option.delete()
        
        return instance





class PollOptionDetailSerializer(PollOptionSerializer):
    has_voted = serializers.SerializerMethodField()
    
    class Meta(PollOptionSerializer.Meta):
        fields = PollOptionSerializer.Meta.fields + ['has_voted']
    
    def get_has_voted(self, obj):
        request = self.context.get('request')
        if request and request.user.is_authenticated:
            return Vote.objects.filter(user=request.user, option=obj).exists()
        return False

class PollDetailSerializer(PollSerializer):
    options = PollOptionDetailSerializer(many=True)
    comments = serializers.SerializerMethodField()
    
    class Meta(PollSerializer.Meta):
        fields = PollSerializer.Meta.fields + ['comments']
    
    def get_comments(self, obj):
        content_type = ContentType.objects.get_for_model(Poll)
        comments = Comment.objects.filter(
            content_type=content_type,
            object_id=obj.id,
            parent=None  # only getting the top level comments
        ).order_by('-created_at')
        return CommentSerializer(comments, many=True).data


class CommentSerializer(serializers.ModelSerializer):
    """Updated serializer with reaction counts and user lists"""
    user = UserMinimalSerializer(read_only=True)
    replies = serializers.SerializerMethodField()
    liked_by = serializers.SerializerMethodField()
    disliked_by = serializers.SerializerMethodField()

    class Meta:
        model = Comment
        fields = [
            'id', 'user', 'content', 'parent', 'created_at', 
            'likes_count', 'dislikes_count', 'liked_by', 'disliked_by', 'replies'
        ]
        read_only_fields = ['id', 'user', 'created_at']

    def get_liked_by(self, obj):
        # Fetch the first 10 users who liked this comment
        # Requires the CommentReaction model suggested in the previous turn
        from apps.socialnetwork.models import CommentReaction
        reactions = CommentReaction.objects.filter(
            comment=obj, 
            reaction_type='LIKE'
        ).select_related('user')[:10]
        return UserMinimalSerializer([r.user for r in reactions], many=True).data

    def get_disliked_by(self, obj):
        # Fetch the first 10 users who disliked this comment
        from apps.socialnetwork.models import CommentReaction
        reactions = CommentReaction.objects.filter(
            comment=obj, 
            reaction_type='DISLIKE'
        ).select_related('user')[:10]
        return UserMinimalSerializer([r.user for r in reactions], many=True).data

    def get_replies(self, obj):
        if obj.replies.exists():
            return CommentSerializer(obj.replies.all(), many=True, context=self.context).data
        return []



class VoteSerializer(serializers.ModelSerializer):
    class Meta:
        model = Vote
        fields = ['id', 'poll', 'option']
        read_only_fields = ['id']
    
    def validate(self, attrs):
        user = self.context['request'].user
        poll = attrs['poll']
        option = attrs['option']
        
        if option not in poll.options.all():
            raise serializers.ValidationError("The option does not belong to this poll.")
        
        if not poll.is_multiple_choice and Vote.objects.filter(user=user, poll=poll).exists():
            raise serializers.ValidationError("You have already voted on this poll.")
        
        if Vote.objects.filter(user=user, poll=poll, option=option).exists():
            raise serializers.ValidationError("You have already voted for this option.")
        
        if poll.end_date and poll.end_date < timezone.now():
            raise serializers.ValidationError("This poll has ended.")
        
        return attrs
    
    def create(self, validated_data):
        user = self.context['request'].user
        vote = Vote.objects.create(user=user, **validated_data)
        
        option = validated_data['option']
        option.votes_count += 1
        option.save()
        
        return vote











class MediaListSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    media_type = serializers.SerializerMethodField()
    created_at = serializers.DateTimeField()
    
    def get_media_type(self, obj):
        return 'photo' if isinstance(obj, Photo) else 'video'
    
    def to_representation(self, instance):
        if isinstance(instance, Photo):
            return PhotoSerializer(instance).data
        elif isinstance(instance, Video):
            return VideoSerializer(instance).data
        return super().to_representation(instance)

class UnifiedMediaUploadSerializer(serializers.Serializer):
    files = serializers.ListField(
        child=serializers.FileField(max_length=None, allow_empty_file=False),
        required=False,
        default=list
    )
    caption = serializers.CharField(required=False, allow_blank=True, default="")
    location = serializers.CharField(required=False, allow_blank=True, default="")
    external_link = serializers.URLField(required=False, allow_blank=True, default="")
    internal_deep_link = serializers.CharField(required=False, allow_blank=True, default="")
    visible_to_staff = serializers.BooleanField(default=True)
    visible_to_clients = serializers.BooleanField(default=True)
    comments_enabled = serializers.BooleanField(default=True)


class PostMediaSerializer(serializers.ModelSerializer):
    url = serializers.SerializerMethodField()

    class Meta:
        model = PostMedia
        fields = ['id', 'url', 'media_type', 'order', 'duration', 'created_at']

    def get_url(self, obj):
        if obj.file:
            request = self.context.get('request')
            if request is not None:
                return request.build_absolute_uri(obj.file.url)
            return obj.file.url
        return None


class SocialPostSerializer(serializers.ModelSerializer):
    user = UserMinimalSerializer(read_only=True)
    media = PostMediaSerializer(source='media_items', many=True, read_only=True)
    media_items = PostMediaSerializer(many=True, read_only=True)
    media_type = serializers.SerializerMethodField()
    image = serializers.SerializerMethodField()
    video_file = serializers.SerializerMethodField()
    has_liked = serializers.SerializerMethodField()

    class Meta:
        model = SocialPost
        fields = [
            'id', 'caption', 'user', 'media_type', 'media', 'media_items',
            'image', 'video_file', 'created_at', 'updated_at',
            'likes_count', 'comments_count', 'has_liked', 'comments_enabled',
            'location', 'external_link', 'internal_deep_link',
            'visible_to_staff', 'visible_to_clients'
        ]
        read_only_fields = ['id', 'user', 'created_at', 'updated_at', 'likes_count', 'comments_count']

    def get_media_type(self, obj):
        items = list(obj.media_items.all())
        if not items:
            return 'text'
        types = {item.media_type for item in items}
        if types == {'image'}:
            return 'photo'
        elif types == {'video'}:
            return 'video'
        return 'mixed'

    def get_image(self, obj):
        request = self.context.get('request')
        first_img = next((m for m in obj.media_items.all() if m.media_type == 'image'), None)
        if first_img and first_img.file:
            if request is not None:
                return request.build_absolute_uri(first_img.file.url)
            return first_img.file.url
        return None

    def get_video_file(self, obj):
        request = self.context.get('request')
        first_vid = next((m for m in obj.media_items.all() if m.media_type == 'video'), None)
        if first_vid and first_vid.file:
            if request is not None:
                return request.build_absolute_uri(first_vid.file.url)
            return first_vid.file.url
        return None

    def get_has_liked(self, obj):
        request = self.context.get('request')
        if request and request.user.is_authenticated:
            content_type = ContentType.objects.get_for_model(SocialPost)
            return Like.objects.filter(
                user=request.user,
                content_type=content_type,
                object_id=obj.id
            ).exists()
        return False


class SocialPostDetailSerializer(SocialPostSerializer):
    comments = serializers.SerializerMethodField()
    liked_by = serializers.SerializerMethodField()

    class Meta(SocialPostSerializer.Meta):
        fields = SocialPostSerializer.Meta.fields + ['comments', 'liked_by']

    def get_comments(self, obj):
        content_type = ContentType.objects.get_for_model(SocialPost)
        comments = Comment.objects.filter(
            content_type=content_type,
            object_id=obj.id,
            parent=None
        ).order_by('-created_at')
        request = self.context.get('request')
        if request and request.user.is_authenticated:
            blocked_ids = UserBlock.get_blocked_user_ids_for(request.user)
            if blocked_ids:
                comments = comments.exclude(user_id__in=blocked_ids)
        return CommentSerializer(comments, many=True, context=self.context).data

    def get_liked_by(self, obj):
        content_type = ContentType.objects.get_for_model(SocialPost)
        likes = Like.objects.filter(content_type=content_type, object_id=obj.id).select_related('user__profile')
        request = self.context.get('request')
        if request and request.user.is_authenticated:
            blocked_ids = UserBlock.get_blocked_user_ids_for(request.user)
            if blocked_ids:
                likes = likes.exclude(user_id__in=blocked_ids)
        likes = likes.order_by('-created_at')[:10]
        return [
            {
                'id': str(like.user.id),
                'username': like.user.username,
                'email': like.user.email,
                'first_name': getattr(like.user, 'first_name', ''),
                'last_name': getattr(like.user, 'last_name', '')
            }
            for like in likes
        ]


class UserBlockSerializer(serializers.ModelSerializer):
    blocker = UserMinimalSerializer(read_only=True)
    blocked = UserMinimalSerializer(read_only=True)
    blocked_user_id = serializers.UUIDField(write_only=True, required=False)

    class Meta:
        model = UserBlock
        fields = [
            'id', 'blocker', 'blocked', 'blocked_user_id',
            'reason', 'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'blocker', 'blocked', 'created_at', 'updated_at']

    def validate_blocked_user_id(self, value):
        request = self.context.get('request')
        if request and request.user.is_authenticated and str(request.user.id) == str(value):
            raise serializers.ValidationError("You cannot block yourself.")
        if not User.objects.filter(id=value).exists():
            raise serializers.ValidationError("User to block does not exist.")
        return value


class AdminUserBlockSerializer(serializers.ModelSerializer):
    blocker = UserMinimalSerializer(read_only=True)
    blocked = UserMinimalSerializer(read_only=True)
    blocker_id = serializers.UUIDField(write_only=True, required=False)
    blocked_user_id = serializers.UUIDField(write_only=True, required=False)
    tenant_name = serializers.CharField(source='tenant.name', read_only=True)

    class Meta:
        model = UserBlock
        fields = [
            'id', 'blocker', 'blocked', 'blocker_id', 'blocked_user_id',
            'tenant', 'tenant_name', 'reason', 'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'blocker', 'blocked', 'tenant', 'tenant_name', 'created_at', 'updated_at']

    def validate(self, attrs):
        blocker_id = attrs.get('blocker_id')
        blocked_user_id = attrs.get('blocked_user_id')
        if blocker_id and blocked_user_id and str(blocker_id) == str(blocked_user_id):
            raise serializers.ValidationError("Blocker and blocked user cannot be the same user.")
        return attrs


class PostReportSerializer(serializers.ModelSerializer):
    reporter = UserMinimalSerializer(read_only=True)
    reported_user = UserMinimalSerializer(read_only=True)
    post = SocialPostSerializer(read_only=True)
    poll = PollSerializer(read_only=True)
    post_id = serializers.UUIDField(write_only=True, required=False, allow_null=True)
    poll_id = serializers.UUIDField(write_only=True, required=False, allow_null=True)
    content_type = serializers.SerializerMethodField()
    reason_display = serializers.CharField(source='get_reason_display', read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    action_taken_display = serializers.CharField(source='get_action_taken_display', read_only=True)

    class Meta:
        model = PostReport
        fields = [
            'id', 'reporter', 'reported_user', 'post', 'poll', 'post_id', 'poll_id',
            'content_type', 'post_snapshot', 'reason', 'reason_display', 'description',
            'status', 'status_display', 'action_taken', 'action_taken_display',
            'created_at', 'updated_at'
        ]
        read_only_fields = [
            'id', 'reporter', 'reported_user', 'post', 'poll', 'content_type',
            'post_snapshot', 'status', 'status_display', 'action_taken',
            'action_taken_display', 'created_at', 'updated_at'
        ]

    def get_content_type(self, obj):
        if obj.poll_id or (isinstance(obj.post_snapshot, dict) and obj.post_snapshot.get('type') == 'poll'):
            return 'poll'
        return 'post'


class PostReportCreateSerializer(serializers.ModelSerializer):
    post_id = serializers.UUIDField(required=False, allow_null=True)
    poll_id = serializers.UUIDField(required=False, allow_null=True)
    post = serializers.UUIDField(required=False, allow_null=True, write_only=True)
    poll = serializers.UUIDField(required=False, allow_null=True, write_only=True)
    reason = serializers.ChoiceField(
        choices=PostReport.ReportReason.choices,
        default=PostReport.ReportReason.OTHER
    )
    description = serializers.CharField(required=False, allow_blank=True, default='')

    class Meta:
        model = PostReport
        fields = ['post_id', 'poll_id', 'post', 'poll', 'reason', 'description']

    def to_internal_value(self, data):
        mutable = data.copy() if hasattr(data, 'copy') else dict(data)
        if not mutable.get('poll_id'):
            for alias in ('pollId', 'poll'):
                if mutable.get(alias):
                    mutable['poll_id'] = mutable.get(alias)
                    break
        if not mutable.get('post_id'):
            for alias in ('postId', 'post', 'target_id', 'content_id'):
                if mutable.get(alias):
                    mutable['post_id'] = mutable.get(alias)
                    break
        ret = super().to_internal_value(mutable)
        if ret.get('poll') and not ret.get('poll_id'):
            ret['poll_id'] = ret['poll']
        if ret.get('post') and not ret.get('post_id'):
            ret['post_id'] = ret['post']
        return ret

    def validate(self, attrs):
        post_id = attrs.get('post_id')
        poll_id = attrs.get('poll_id')
        request = self.context.get('request')
        user = getattr(request, 'user', None) if request else None
        tenant = (
            getattr(request, 'tenant', None)
            or (getattr(user, 'tenant', None) if user and user.is_authenticated else None)
        )

        if not post_id and not poll_id:
            raise serializers.ValidationError({
                'post_id': "Either post_id or poll_id is required."
            })

        post_qs = SocialPost.all_objects.filter(tenant=tenant) if tenant else SocialPost.all_objects.all()
        poll_qs = Poll.all_objects.filter(tenant=tenant) if tenant else Poll.all_objects.all()
        report_qs = PostReport.all_objects.filter(tenant=tenant) if tenant else PostReport.all_objects.all()

        resolved_post = None
        resolved_poll = None

        if poll_id:
            resolved_poll = poll_qs.filter(id=poll_id).first()
            if not resolved_poll:
                raise serializers.ValidationError({'poll_id': "Poll does not exist."})
            if user and user.is_authenticated and resolved_poll.user_id == user.id:
                raise serializers.ValidationError({'poll_id': "You cannot report your own poll."})
            if user and user.is_authenticated:
                existing = report_qs.filter(
                    reporter=user,
                    poll=resolved_poll,
                    status__in=[PostReport.ReportStatus.PENDING, PostReport.ReportStatus.UNDER_REVIEW]
                ).first()
                if existing:
                    raise serializers.ValidationError(
                        "You have already reported this poll. Your report is currently under review."
                    )
        elif post_id:
            resolved_post = post_qs.filter(id=post_id).first()
            if resolved_post:
                if user and user.is_authenticated and resolved_post.user_id == user.id:
                    raise serializers.ValidationError({'post_id': "You cannot report your own post."})
                if user and user.is_authenticated:
                    existing = report_qs.filter(
                        reporter=user,
                        post=resolved_post,
                        status__in=[PostReport.ReportStatus.PENDING, PostReport.ReportStatus.UNDER_REVIEW]
                    ).first()
                    if existing:
                        raise serializers.ValidationError(
                            "You have already reported this post. Your report is currently under review."
                        )
            else:
                resolved_poll = poll_qs.filter(id=post_id).first()
                if resolved_poll:
                    if user and user.is_authenticated and resolved_poll.user_id == user.id:
                        raise serializers.ValidationError({'post_id': "You cannot report your own poll."})
                    if user and user.is_authenticated:
                        existing = report_qs.filter(
                            reporter=user,
                            poll=resolved_poll,
                            status__in=[PostReport.ReportStatus.PENDING, PostReport.ReportStatus.UNDER_REVIEW]
                        ).first()
                        if existing:
                            raise serializers.ValidationError(
                                "You have already reported this poll. Your report is currently under review."
                            )
                else:
                    raise serializers.ValidationError({'post_id': "Post or poll does not exist."})

        attrs['resolved_post'] = resolved_post
        attrs['resolved_poll'] = resolved_poll
        return attrs


class PostReportUpdateSerializer(serializers.ModelSerializer):
    reason = serializers.ChoiceField(choices=PostReport.ReportReason.choices, required=False)
    description = serializers.CharField(required=False, allow_blank=True)

    class Meta:
        model = PostReport
        fields = ['reason', 'description']


class AdminPostReportSerializer(serializers.ModelSerializer):
    reporter = UserMinimalSerializer(read_only=True)
    reported_user = UserMinimalSerializer(read_only=True)
    post = SocialPostSerializer(read_only=True)
    poll = PollSerializer(read_only=True)
    reviewed_by = UserMinimalSerializer(read_only=True)
    content_type = serializers.SerializerMethodField()
    reason_display = serializers.CharField(source='get_reason_display', read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    action_taken_display = serializers.CharField(source='get_action_taken_display', read_only=True)
    tenant_name = serializers.CharField(source='tenant.name', read_only=True)

    class Meta:
        model = PostReport
        fields = [
            'id', 'tenant', 'tenant_name', 'reporter', 'reported_user',
            'post', 'poll', 'content_type', 'post_snapshot', 'reason', 'reason_display',
            'description', 'status', 'status_display',
            'admin_notes', 'action_taken', 'action_taken_display',
            'reviewed_by', 'reviewed_at', 'created_at', 'updated_at'
        ]
        read_only_fields = [
            'id', 'tenant', 'tenant_name', 'reporter', 'reported_user',
            'post', 'poll', 'content_type', 'post_snapshot', 'reviewed_by', 'reviewed_at',
            'created_at', 'updated_at'
        ]

    def get_content_type(self, obj):
        if obj.poll_id or (isinstance(obj.post_snapshot, dict) and obj.post_snapshot.get('type') == 'poll'):
            return 'poll'
        return 'post'


class AdminReportActionSerializer(serializers.Serializer):
    action = serializers.ChoiceField(choices=[
        ('delete_post', 'Delete Post'),
        ('delete_poll', 'Delete Poll'),
        ('hide_post', 'Hide Post'),
        ('hide_poll', 'Hide Poll'),
        ('dismiss', 'Dismiss Report'),
        ('warn_user', 'Warn User'),
        ('user_warned', 'Warn User'),
        ('block_user', 'Block User'),
    ])
    admin_notes = serializers.CharField(required=False, allow_blank=True, default='')