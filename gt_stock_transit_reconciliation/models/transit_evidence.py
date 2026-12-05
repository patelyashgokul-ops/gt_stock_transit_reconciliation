from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError


class Evidence(models.Model):
    _name = 'gt.transit.evidence'
    _description = 'Versioned case evidence'
    _check_company_auto = True
    case_id = fields.Many2one('gt.transit.discrepancy', required=True, check_company=True, ondelete='restrict', index=True)
    company_id = fields.Many2one(related='case_id.company_id', store=True, index=True)
    category = fields.Selection([(x, x.title()) for x in ['delivery', 'transport', 'counting', 'damage', 'correction', 'other']], default='other', required=True)
    attachment_id = fields.Many2one('ir.attachment', required=True, ondelete='restrict')
    description = fields.Text(required=True)
    uploaded_by = fields.Many2one('res.users', readonly=True)
    uploaded_at = fields.Datetime(readonly=True)
    checksum = fields.Char(readonly=True)
    revision = fields.Integer(default=1, readonly=True)
    active = fields.Boolean(default=True, readonly=True)
    _attachment_unique = models.Constraint('UNIQUE(attachment_id)', 'An attachment belongs to one evidence version.')

    def _validate_accessible(self):
        self.check_access('read')
        for evidence in self:
            attachment = evidence.attachment_id
            attachment.check_access('read')
            if (attachment.res_model != 'gt.transit.discrepancy' or attachment.res_id != evidence.case_id.id or
                attachment.company_id != evidence.company_id or attachment.public or attachment.access_token or
                attachment.type != 'binary' or not attachment.file_size or not attachment.checksum or
                attachment.checksum != evidence.checksum):
                raise ValidationError('Evidence must be a private, intact, nonempty attachment owned by this authorized case and company.')

    @api.model_create_multi
    def create(self, vals_list):
        records = self.browse()
        for incoming in vals_list:
            if set(incoming) - {'case_id', 'attachment_id', 'category', 'description'}:
                raise AccessError('Evidence identity and version fields are system managed.')
            vals = dict(incoming)
            case_id = vals.get('case_id', self.env.context.get('default_case_id'))
            if type(case_id) is not int or case_id <= 0:
                raise ValidationError('Select an accessible investigation before registering evidence.')
            vals['case_id'] = case_id
            case = self.env['gt.transit.discrepancy'].browse(case_id).exists()
            if not case:
                raise ValidationError('Select an accessible investigation before registering evidence.')
            case._authorize(investigator=True)
            case._lock_workflow()
            if case.status in ('pending_approval', 'resolved'):
                raise UserError('Withdraw or reopen before adding evidence.')
            attachment = self.env['ir.attachment'].browse(vals.get('attachment_id')).exists()
            attachment.ensure_one()
            attachment.check_access('read')
            vals.update(uploaded_by=self.env.uid, uploaded_at=fields.Datetime.now(), checksum=attachment.checksum,
                        revision=1, active=True)
            record = super(Evidence, self.with_context({}, allowed_company_ids=self.env.companies.ids)).create(vals)
            record._validate_accessible()
            case._set({'case_revision': case.case_revision + 1})
            case._event('evidence_added', 'Evidence metadata and checksum captured.', current={'evidence': record.id, 'revision': 1})
            records |= record
        return records

    def write(self, vals):
        raise AccessError('Evidence versions are immutable. Supersede and add a new attachment.')

    def unlink(self):
        raise AccessError('Evidence history cannot be deleted.')

    def action_supersede(self):
        self.ensure_one()
        case = self.case_id
        case._authorize(investigator=True)
        with self.env.cr.savepoint():
            case._lock_workflow()
            if case.status in ('pending_approval', 'resolved'):
                raise UserError('Withdraw or reopen before superseding evidence.')
            if self.active:
                super(Evidence, self).write({'active': False})
                case._set({'case_revision': case.case_revision + 1})
                case._event('evidence_superseded', current={'evidence': self.id, 'revision': self.revision})
        return True


class Attachment(models.Model):
    _inherit = 'ir.attachment'

    def _guard_transit_evidence(self, vals=None):
        # Scoped elevation finds only references to the exact attachments being
        # changed; it returns no foreign metadata to the caller.
        evidence = self.env['gt.transit.evidence'].sudo().with_context(active_test=False).search([('attachment_id', 'in', self.ids)])
        if evidence:
            raise AccessError('Evidence attachment versions cannot be replaced, exposed, reassigned or deleted.')
        for attachment in self:
            if attachment.res_model == 'gt.transit.discrepancy' and attachment.res_id:
                case = self.env['gt.transit.discrepancy'].browse(attachment.res_id)
                case._authorize(investigator=True)
                case._lock_workflow()
                if case.status in ('pending_approval', 'resolved'):
                    raise AccessError('Submitted or approved case attachments are protected.')
        vals = vals or {}
        if vals.get('res_model') == 'gt.transit.discrepancy':
            case = self.env['gt.transit.discrepancy'].browse(vals.get('res_id')).exists()
            case._authorize(investigator=True)
            if vals.get('public') or vals.get('access_token') or vals.get('company_id', case.company_id.id) != case.company_id.id:
                raise AccessError('Case attachments must remain private and in the case company.')

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if 'res_model' not in vals and self.env.context.get('default_res_model') == 'gt.transit.discrepancy':
                vals['res_model'] = 'gt.transit.discrepancy'
                vals.setdefault('res_id', self.env.context.get('default_res_id'))
            if vals.get('res_model') == 'gt.transit.discrepancy' and vals.get('res_id'):
                case = self.env['gt.transit.discrepancy'].browse(vals['res_id'])
                case._authorize(investigator=True)
                case._lock_workflow()
                if case.status in ('pending_approval', 'resolved') or vals.get('public') or vals.get('access_token'):
                    raise AccessError('Withdraw or reopen before uploading private evidence.')
                vals['company_id'] = case.company_id.id
                vals['public'] = False
                vals['access_token'] = False
        return super().create(vals_list)

    def write(self, vals):
        self._guard_transit_evidence(vals)
        for attachment in self.filtered(lambda a: a.res_model == 'gt.transit.discrepancy'):
            if vals.get('public') or vals.get('access_token'):
                raise AccessError('Case attachments cannot be publicly exposed.')
        return super().write(vals)

    def unlink(self):
        self._guard_transit_evidence()
        return super().unlink()
